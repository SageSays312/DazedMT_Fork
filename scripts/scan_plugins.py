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
TEXT_TAGS = ("@plugindesc", "@help", "@text", "@command", "@arg")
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


# Screen-text calls found in code. First argument must be a string literal.


def _code_text_ok(arg_name: str, value: str) -> bool:
    """Reject internal keys, not just any literal."""
    v = value.strip()
    if not translatable_text(v):
        return False
    if v.startswith("u_") or v.endswith("_"):
        return False
    if re.fullmatch(r"[a-z][a-zA-Z0-9_]*", v) and "_" in v:
        return False  # snake_case key, not a label
    if re.fullmatch(r"[a-z][a-z0-9]*[A-Z][a-zA-Z0-9]*", v):
        return False  # camelCase key
    if arg_name == "addcommand" and re.fullmatch(r"[a-z][a-z0-9_]*", v) and not re.search(r"[A-Z]", v):
        # addCommand('exitGame') style registration keys are lowercase symbols.
        if "_" in v or v in ("exit", "cancel", "ok", "yes", "no", "back"):
            return False
    return True


def scan_code_text(path: Path) -> list[dict]:
    """Find string literals drawn on screen, read-only, parsed as JS.

    Uses a real JS parser, so comments, template text and nested calls are not
    mistaken for draw calls, and the argument list is exact. Only a string
    literal in the first argument is reported; expressions are skipped.
    """
    import esprima

    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = esprima.parseScript(text)
    except Exception:
        return []  # not valid standalone JS; header scan still applies

    names = {"drawtextex", "drawtextwithcontrols", "drawtext", "drawitemname", "addcommand"}
    found = []

    def callee_name(call):
        callee = call.callee
        if callee.type == "Identifier":
            return callee.name
        if callee.type == "MemberExpression" and not callee.computed:
            prop = callee.property
            return prop.name if prop.type == "Identifier" else None
        return None

    def walk(node):
        if isinstance(node, esprima.nodes.Node):
            if node.type == "CallExpression":
                name = callee_name(node)
                if name and name.lower() in names:
                    args = node.arguments or []
                    if args and args[0].type == "Literal" and isinstance(args[0].value, str):
                        value = args[0].value.strip()
                        if _code_text_ok(name.lower(), value):
                            quote = args[0].raw[:1] if args[0].raw else "'"
                            found.append({
                                "file": path.name,
                                "kind": name.lower(),
                                "text": value,
                                "quote": quote,  # ' or " as written in source
                                "source": args[0].raw,  # original literal verbatim
                            })
            for child in vars(node).values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(tree)
    return found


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
              "files_scanned": len(files), "tags": Counter(), "candidates": [],
              "draw_candidates": []}
    for path in files:
        header = HEADER_RE.search(path.read_text(encoding="utf-8", errors="replace"))
        if header:
            for line in header.group(0).splitlines():
                m = HEADER_LINE_RE.match(line)
                if m:
                    report["tags"][m.group(1).lower()] += 1
        report["candidates"].extend(scan_header(path, include_desc=include_desc))
        report["draw_candidates"].extend(scan_code_text(path))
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
    print(f"\ntranslatable candidates (header): {len(report['candidates'])}")
    kinds = Counter(c["kind"] for c in report["candidates"])
    for kind, count in kinds.most_common():
        print(f"  {count:5}  {kind}")
    print("\nfirst 12 candidates:")
    for c in report["candidates"][:12]:
        preview = c["text"].replace("\n", " / ")[:100]
        print(f"  [{c['kind']}] {c['file']}: {preview}")
    print(f"\ndrawn-on-screen candidates (code): {len(report['draw_candidates'])}")
    for c in report["draw_candidates"][:12]:
        preview = c["text"].replace("\n", " / ")[:100]
        print(f"  [{c['kind']}] {c['file']}: {preview}")
    if args.json:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nfull report written to {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
