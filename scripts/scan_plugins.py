#!/usr/bin/env python3
"""Scan RPG Maker MV/MZ plugins for translatable text, read-only.

Usage:
    python scripts/scan_plugins.py <game or plugins dir> [--json OUT]

Scans *.js in www/js/plugins (or a plugins dir). Produces a list of
translatable candidates: standard RPG Maker header fields (@plugindesc, @help,
@text, @desc, @note) and user-visible parameters inside strings. Nothing is
translated and no file is modified.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

HEADER_RE = re.compile(r"/\*:.*?\*/", re.DOTALL)
# Tags whose text is shown to the player. @desc documents a parameter for the
# plugin author; it is only included with --include-desc.
TEXT_TAGS = ("@plugindesc", "@help", "@text", "@note", "@command", "@arg")
DESC_TAGS = ("@desc",)
# Tags whose value is a setting, never translated.
SAFE_TAGS = (
    "@author", "@version", "@base", "@orderAfter", "@orderBefore",
    "@default", "@type", "@parent", "@param", "@command", "@arg", "@command", "@url",
    "@min", "@max", "@on", "@off", "@option", "@value", "@filename", "@require",
)
HEADER_LINE_RE = re.compile(r"^\s*\*?\s*(@[A-Za-z]+)\s*(.*)$")
CYRILLIC = re.compile(r"[\u0400-\u04FF]")
CJK = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")


def find_plugins_dir(root: Path) -> Path | None:
    root = root.expanduser().resolve()
    for candidate in (root / "www" / "js" / "plugins", root / "js" / "plugins", root):
        if candidate.is_dir() and any(candidate.glob("*.js")):
            return candidate
    return None


def translatable_text(text: str) -> bool:
    """Text worth translating: contains letters and is not code/path/setting."""
    t = text.strip()
    if len(t) < 2:
        return False
    if t in ("true", "false", "null", "undefined", "on", "off", "auto", "none"):
        return False
    if t.isdigit():
        return False
    if "/" in t or "\\" in t or t.endswith(".js") or t.endswith(".png"):
        return False
    # Must contain a letter; ignore pure punctuation/emoji.
    if not re.search(r"[A-Za-z\u3040-\u30ff\u4e00-\u9fff\u0400-\u04ff]", t):
        return False
    return True


def scan_header(path: Path, include_desc: bool = False) -> list[dict]:
    """Extract translatable fields from the RPG Maker header comment block."""
    text = path.read_text(encoding="utf-8", errors="replace")
    candidates = []
    match = HEADER_RE.search(text)
    if not match:
        return candidates
    body = match.group(0)
    active_tags = TEXT_TAGS + (DESC_TAGS if include_desc else ())
    current_tag = None
    current_lines: list[str] = []

    def flush():
        if current_tag in active_tags and current_lines:
            value = "\n".join(current_lines).strip()
            value = value.rstrip("/").strip()  # drop the */ close marker tail
            if value and translatable_text(value.split("\n")[0]):
                candidates.append({
                    "file": path.name,
                    "kind": current_tag.lstrip("@"),
                    "text": value,
                })

    # Strip the comment terminator first; never scan past the header block.
    body = body[:-2] if body.endswith("*/") else body
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if line.startswith("*"):
            line = line[1:].strip()
        tag_match = HEADER_LINE_RE.match(raw_line)
        if tag_match:
            flush()
            current_tag = tag_match.group(1).lower()
            rest = tag_match.group(2).strip()
            current_lines = [rest] if rest else []
        elif current_tag in active_tags and line and line != "/":
            current_lines.append(line)
    flush()
    return [c for c in candidates if c["text"].strip()]


def scan(root: Path, include_desc: bool = False) -> dict:
    plugins_dir = find_plugins_dir(root)
    files = sorted(plugins_dir.glob("*.js")) if plugins_dir else []
    report = {"root": str(root), "plugins_dir": str(plugins_dir) if plugins_dir else None,
              "files_scanned": len(files), "tags": Counter(), "candidates": []}
    for path in files:
        header = HEADER_RE.search(path.read_text(encoding="utf-8", errors="replace"))
        if header:
            for line in header.group(0).splitlines():
                m = HEADER_LINE_RE.match(line)
                if m:
                    report["tags"][m.group(1).lower()] += 1
        report["candidates"].extend(scan_header(path, include_desc=include_desc))
    report["tags"] = dict(report["tags"].most_common())
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path, help="game root or plugins directory")
    ap.add_argument("--json", type=Path, help="write the full report to this JSON file")
    ap.add_argument("--include-desc", action="store_true",
                    help="also translate @desc parameter documentation (author-facing)")
    args = ap.parse_args()

    report = scan(args.root, include_desc=args.include_desc)
    print(f"plugins dir: {report['plugins_dir']}")
    print(f"files scanned: {report['files_scanned']}")
    print("\nheader tags seen:")
    for tag, count in report["tags"].items():
        mark = "TRANSLATE" if tag in TEXT_TAGS or (tag in DESC_TAGS and args.include_desc) else "keep"
        print(f"  {count:5}  {tag:16} {mark}")
    print(f"\ntranslatable candidates: {len(report['candidates'])}")
    kinds = Counter(c["kind"] for c in report["candidates"])
    for kind, count in kinds.most_common():
        print(f"  {count:5}  {kind}")
    print("\nfirst 12 candidates:")
    for c in report["candidates"][:12]:
        preview = c["text"].replace("\n", " / ")[:100]
        print(f"  [{c['kind']}] {c['file']}: {preview}")
    if args.json:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nfull report written to {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
