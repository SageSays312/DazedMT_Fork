#!/usr/bin/env python3
"""Scan RPG Maker MV/MZ plugins for translatable text, read-only.

Usage:
    python scripts/scan_plugins.py <game or plugins dir> [--json OUT]

Scans code strings in ``www/js/plugins/*.js`` and player-facing parameter
values in ``www/js/plugins.js``. Header fields (@plugindesc/@help/@text) are
editor-facing and only included with ``--include-header``; ``@desc`` and
``plugins.js`` descriptions are never scanned. Nothing is translated and no
file is modified.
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
TEXT_TAGS = ("@plugindesc", "@help", "@text")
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
    for candidate in (root / "www" / "js" / "plugins", root / "js" / "plugins",
                      root / "plugins", root):
        if candidate.is_dir() and any(candidate.glob("*.js")):
            return candidate
    return None


def find_plugins_js(plugins_dir: Path | None) -> Path | None:
    """Locate the project's ``plugins.js`` next to the plugins folder."""
    if plugins_dir is None:
        return None
    for candidate in (plugins_dir / "plugins.js", plugins_dir.parent / "plugins.js"):
        if candidate.is_file():
            return candidate
    return None


# Values that are editor/UI boilerplate or structural JSON, never player-facing
# prose. Compared case-insensitively against the stripped value.
_NON_TRANSLATABLE = {
    "true", "false", "null", "undefined", "on", "off", "auto", "none",
    "n/a", "na", "plugin parameters", "read the help file",
}
_STRUCTURAL_RE = re.compile(r"^[\[\]\{\}\s,]*$")


def translatable_text(text: str) -> bool:
    """Text worth translating: contains letters and is not code/path/setting."""
    t = text.strip()
    if len(t) < 2:
        return False
    if t.lower() in _NON_TRANSLATABLE:
        return False
    if t.isdigit():
        return False
    if _STRUCTURAL_RE.match(t):
        return False
    if "/" in t or "\\" in t or t.endswith(".js") or t.endswith(".png"):
        return False
    # Must contain a letter; ignore pure punctuation/emoji.
    if not re.search(r"[A-Za-z\u3040-\u30ff\u4e00-\u9fff\u0400-\u04ff]", t):
        return False
    return True


def _json_text_ok(text: str) -> bool:
    """Quality gate for text pulled out of JSON-in-string plugin parameters.

    Same idea as translatable_text but without the path/extension rejection:
    JSON parameter values legitimately contain slashes and punctuation, so only
    boilerplate, structural fragments, bare numbers, and letter-less strings are
    dropped here. This is what keeps '[]', 'true', 'Plugin Parameters',
    'Undefined' and 'READ THE HELP FILE' out of the candidate list.
    """
    t = text.strip()
    if len(t) < 2:
        return False
    if t.lower() in _NON_TRANSLATABLE:
        return False
    if t.isdigit():
        return False
    if _STRUCTURAL_RE.match(t):
        return False
    # Some plugins wrap values/code in an extra quote layer; classify the core.
    core = t
    if len(core) >= 2 and core[0] == core[-1] and core[0] in "\"'":
        core = core[1:-1].strip()
    # JS eval/code fragments (e.g. "return 'Text';", "// comment", "const x = $dataY;")
    # are setting expressions, not player-facing prose.
    if core.startswith(("//", "/*", "*")):
        return False
    if re.match(r"^(return|function|var|let|const|if|for|while|switch|try|new|await|async)\b", core, re.I):
        return False
    if re.search(r"\b(?:TextManager|SceneManager|BattleManager|Graphics|Window_[A-Za-z]+)\b", core):
        return False
    if re.search(r"\$data|\$plugins|\$game|\$message|\barguments\s*\[|\bparseInt\s*\(|=>|\bthis\s*[.\[]|\bfunction\s*\(", core):
        return False
    # A lone control code/placeholder like \P[1] or \c[5] is not prose.
    if re.fullmatch(r"\\[A-Za-z]+(?:\[\d+\])?", core):
        return False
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


# Parameter keys that usually hold text the player sees.
_PARAM_TEXT_KEY_RE = re.compile(
    r"text|label|name|help|format|command|title|message|word|phrase|hint|"
    r"notice|prompt|confirm|cancel|menu|term|vocab|battle|victory|defeat|"
    r"gameover|quest|status|currency|gold|exp|level|unit",
    re.I,
)
# Keys that are settings even when they contain a word like "name" or "text".
_PARAM_SETTING_KEY_RE = re.compile(
    r"\b(?:font|align(?:ment)?|size|width|height|colou?r|opacity|scale|"
    r"position|offset|speed|volume|pitch|pan|rate|ratio|duration|delay|"
    r"resolve|formula|expression|script|code|regex|pattern|path|file(?:name)?|"
    r"folder|url|switch|variable|background|skin|sound|music|se|bgm|bgs|me|"
    r"image|picture|icon)\b",
    re.I,
)


def _parameter_text_ok(param_name: str, value: str) -> bool:
    """True for a plugin parameter value that is probably player-facing text."""
    if not translatable_text(value):
        return False
    s = value.strip()
    if len(s) > 1000:
        return False
    # Values stored with their own surrounding quotes are embedded code.
    if len(s) >= 2 and s[0] in "'\"" and s[-1] == s[0]:
        return False
    if _PARAM_SETTING_KEY_RE.search(param_name):
        return False
    if re.search(r"[$\\{}\[\];=<>]|\bthis\.|\bfunction\b|=>|&&|\|\|", s):
        return False
    if re.search(r"\s[+\-*/]\s|\bGraphics\.|\bscreen\w*\b|\bBattleManager\.|\buser\.|\bWindow_", s):
        return False
    if s.startswith(("#", "//", "/*", "@")):
        return False
    if "," in s:
        parts = [part.strip() for part in s.split(",")]
        if all(re.fullmatch(r"[A-Z][A-Za-z0-9\-]*(?: [A-Z][A-Za-z0-9\-]*)*", part)
               for part in parts):
            return False  # font stack
    if re.search(r"\b(sans-serif|serif|monospace|cursive|fantasy)\b", s, re.I):
        return False
    if re.fullmatch(r"[a-z][a-z0-9_]*", s):
        return False  # enum/identifier setting
    if re.fullmatch(r"[A-Za-z]+", s) and len(s) <= 3:
        return False  # short flag/enum, not a label
    if re.search(r"\d", s) and not re.search(r"[\s%]", s):
        return False  # identifier like Cursor1
    # CJK/Cyrillic prose is source text even without spaces (e.g. "はい").
    if re.search(r"[\u3040-\u30ff\u4e00-\u9fff\u0400-\u04ff]", s):
        return True
    return bool(_PARAM_TEXT_KEY_RE.search(param_name)
                or re.search(r"[\s%&!?.:'+\-]", s))


def _property_name(prop):
    key = getattr(prop, "key", None)
    if key is None:
        return None
    if getattr(key, "type", "") == "Identifier":
        return key.name
    if getattr(key, "type", "") == "Literal":
        return key.value
    return None


def _is_json_param(param_name: str, value: str) -> bool:
    name_l = (param_name or "").lower().replace(" ", "")
    if "backgroundtext" in name_l:
        return True
    s = (value or "").strip()
    if (s.startswith("[") and s.endswith("]")) or (s.startswith("{") and s.endswith("}")):
        try:
            import json
            json.loads(s)
            return True
        except Exception:
            return False
    return False


# Key name substrings (lowercased) that indicate player-facing text.
_KEY_SUBSTRINGS = ("text", "texts", "value", "desc", "description", "label",
                   "title", "message", "content", "hint", "tooltip")

# RPG Maker MZ struct value suffixes used by VisuStella-style plugins. The
# suffix declares the value's type: text-bearing containers are
# struct/arraystruct (JSON-in-string objects) and arrayjson (arrays of
# JSON-encoded strings); the rest are numbers, code or identifier slots.
_STRUCT_TYPE_RE = re.compile(
    r":(arraystruct|struct|arrayjson|arraystr|json|str|num|eval|func|bool|arraynum)$",
    re.I,
)
# Struct value types that never hold player-facing prose.
_NON_TEXT_STRUCT_TYPES = {"num", "eval", "func", "bool", "arraynum", "arraystr"}
# Quest-data field base names (type suffix stripped) that are player-facing.
_QUEST_TEXT_KEYS = {
    "categoryname", "title", "difficulty", "from", "location", "description",
    "objectives", "rewards", "subtext", "quotes", "header", "footer",
}


def _struct_type(key: str):
    m = _STRUCT_TYPE_RE.search(key)
    return m.group(1).lower() if m else None


def _is_translatable_key(key: str) -> bool:
    kl = key.lower()
    if any(sub in kl for sub in _KEY_SUBSTRINGS):
        return True
    stype = _struct_type(key)
    base = key.rsplit(":", 1)[0].lower() if stype else kl
    return base in _QUEST_TEXT_KEYS


def _loads_json(value):
    try:
        return json.loads(value)
    except Exception:
        return None


def _extract_json_texts_from_obj(obj, path_prefix="", depth=0):
    """Walk parsed JSON and collect player-facing text with resolvable paths.

    Struct-type aware: ``:struct``/``:arraystruct`` values are JSON strings and
    are parsed and recursed into; ``:arrayjson`` values are arrays of
    JSON-encoded strings (each element is one text slot); ``:num``/``:eval``/
    ``:func``/``:bool``/``:arraynum``/``:arraystr`` values are settings, code
    or identifier lists and are never offered. Paths use the grammar ``[i]``
    and ``.key`` (root dict keys bare) so write-back can resolve them — see
    ``modules/pluginscan._parse_json_path``.
    """
    if depth > 6:
        return []
    results = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = k.lower()
            if "texture" in kl:
                continue
            child = f"{path_prefix}.{k}" if path_prefix else k
            stype = _struct_type(k)
            if stype in ("arraystruct", "struct") and isinstance(v, str):
                # Nested struct/arraystruct: the value is a JSON string.
                inner = _loads_json(v)
                if inner is not None:
                    results.extend(_extract_json_texts_from_obj(inner, child, depth + 1))
                continue
            if stype == "arrayjson" and isinstance(v, str):
                # Array of JSON-encoded strings (multi-line text slots).
                arr = _loads_json(v)
                if isinstance(arr, list):
                    for i, item in enumerate(arr):
                        if not isinstance(item, str):
                            continue
                        txt = item
                        deeper = _loads_json(item)
                        if isinstance(deeper, str):
                            txt = deeper
                        if _json_text_ok(txt):
                            results.append({"path": f"{child}[{i}]", "text": txt})
                continue
            if stype in _NON_TEXT_STRUCT_TYPES:
                continue
            if _is_translatable_key(k):
                if isinstance(v, str):
                    if _json_text_ok(v):
                        results.append({"path": child, "text": v})
                elif isinstance(v, list):
                    for i, item in enumerate(v):
                        if isinstance(item, str):
                            if _json_text_ok(item):
                                results.append({"path": f"{child}[{i}]", "text": item})
                        elif isinstance(item, (dict, list)):
                            results.extend(_extract_json_texts_from_obj(
                                item, f"{child}[{i}]", depth + 1))
                elif isinstance(v, dict):
                    results.extend(_extract_json_texts_from_obj(v, child, depth + 1))
            else:
                if isinstance(v, (dict, list)):
                    results.extend(_extract_json_texts_from_obj(v, child, depth + 1))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            if isinstance(item, str):
                # String-wrapped JSON container (e.g. arraystruct elements).
                inner = _loads_json(item)
                if isinstance(inner, (dict, list)):
                    results.extend(_extract_json_texts_from_obj(
                        inner, f"{path_prefix}[{i}]", depth + 1))
                continue
            results.extend(_extract_json_texts_from_obj(
                item, f"{path_prefix}[{i}]", depth + 1))
    return results


def _extract_json_param_texts(value: str, plugin_name: str, param_name: str) -> list:
    data = _loads_json(value)
    if data is None:
        return []
    items = []
    def _should_skip(jp: str, txt: str) -> bool:
        jpl = (jp or "").lower()
        # Skip titleX, titleY, commandText fields (usually coords/commands, not user text)
        if "titlex" in jpl or "titley" in jpl or "commandtext" in jpl:
            return True
        # Skip obvious code expressions
        if "TooltipManager." in txt or "vocab(" in txt:
            return True
        return False
    if isinstance(data, list):
        for i, el in enumerate(data):
            if isinstance(el, str):
                inner = _loads_json(el)
                if not isinstance(inner, (dict, list)):
                    continue
                source_texts = _extract_json_texts_from_obj(inner, f"[{i}]")
            elif isinstance(el, (dict, list)):
                source_texts = _extract_json_texts_from_obj(el, f"[{i}]")
            else:
                continue
            for it in source_texts:
                jp = it.get("path", "")
                if _should_skip(jp, it["text"]):
                    continue
                items.append({
                    "kind": "param_json_text",
                    "text": it["text"],
                    "json_path": jp,
                    "plugin": plugin_name,
                    "param": param_name,
                })
    elif isinstance(data, dict):
        for it in _extract_json_texts_from_obj(data, ""):
            jp = it.get("path", "")
            if _should_skip(jp, it["text"]):
                continue
            items.append({
                "kind": "param_json_text",
                "text": it["text"],
                "json_path": jp,
                "plugin": plugin_name,
                "param": param_name,
            })
    return items


def scan_plugins_js(path: Path) -> list[dict]:
    """Read player-facing values from ``plugins.js`` parameter entries.

    Only ``parameters`` values are candidates; ``description`` is editor-facing
    and deliberately ignored. Values are located by the JS parser so write-back
    can replace exactly that literal and leave the rest of the file untouched.
    """
    import esprima

    text = path.read_text(encoding="utf-8-sig", errors="replace")
    try:
        tree = esprima.parseScript(text, {"range": True})
    except Exception:
        return []

    plugins_array = None
    for statement in tree.body:
        if getattr(statement, "type", "") != "VariableDeclaration":
            continue
        for declaration in statement.declarations:
            target = getattr(declaration, "id", None)
            init = getattr(declaration, "init", None)
            if getattr(target, "name", None) == "$plugins" and init is not None \
                    and getattr(init, "type", "") == "ArrayExpression":
                plugins_array = init
                break
    if plugins_array is None:
        return []

    found = []
    for entry in plugins_array.elements:
        if entry is None or getattr(entry, "type", "") != "ObjectExpression":
            continue
        props = {}
        for prop in entry.properties:
            if getattr(prop, "type", "") != "Property":
                continue
            name = _property_name(prop)
            if name is not None:
                props[str(name)] = prop

        name_prop = props.get("name")
        plugin_name = getattr(getattr(name_prop, "value", None), "value", None)
        params_prop = props.get("parameters")
        params = getattr(params_prop, "value", None)
        if not isinstance(plugin_name, str) or params is None \
                or getattr(params, "type", "") != "ObjectExpression":
            continue

        for prop in params.properties:
            if getattr(prop, "type", "") != "Property":
                continue
            param_name = _property_name(prop)
            value_node = getattr(prop, "value", None)
            if not isinstance(param_name, str) or value_node is None:
                continue
            if getattr(value_node, "type", "") != "Literal":
                continue
            value = getattr(value_node, "value", None)
            if not isinstance(value, str):
                continue
            # Special handling for JSON-in-string params (e.g. Background Texts)
            if _is_json_param(param_name, value):
                json_items = _extract_json_param_texts(value, plugin_name, param_name)
                raw = getattr(value_node, "raw", None) or ""
                rng = getattr(value_node, "range", None)
                for ji in json_items:
                    found.append({
                        "file": path.name,
                        "kind": ji["kind"],
                        "text": ji["text"],
                        "tag": "",
                        "source": raw,
                        "quote": raw[:1] if raw else "'",
                        "start": int(rng[0]) if rng else None,
                        "end": int(rng[1]) if rng else None,
                        "origin": "plugins",
                        "plugin": plugin_name,
                        "param": param_name,
                        "json_path": ji.get("json_path", ""),
                    })
                continue
            if not _parameter_text_ok(param_name, value):
                continue
            raw = getattr(value_node, "raw", None) or ""
            rng = getattr(value_node, "range", None)
            found.append({
                "file": path.name,
                "kind": "parameter",
                "text": value,
                "tag": "",
                "source": raw,
                "quote": raw[:1] if raw else "'",
                "start": int(rng[0]) if rng else None,
                "end": int(rng[1]) if rng else None,
                "origin": "plugins",
                "plugin": plugin_name,
                "param": param_name,
            })
    return found


def scan_code_text(path: Path) -> list[dict]:
    """Find string literals drawn on screen, read-only, parsed as JS.

    Uses a real JS parser, so comments, template text and nested calls are not
    mistaken for draw calls, and the argument list is exact. Only a string
    literal in the first argument is reported; expressions are skipped.
    """
    import esprima

    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = esprima.parseScript(text, {"range": True})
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
                            rng = getattr(args[0], "range", None)
                            found.append({
                                "file": path.name,
                                "kind": name.lower(),
                                "text": value,
                                "quote": quote,  # ' or " as written in source
                                "source": args[0].raw,  # original literal verbatim
                                "start": int(rng[0]) if rng else None,
                                "end": int(rng[1]) if rng else None,
                                "origin": "code",
                                "tag": "",
                            })
            for child in vars(node).values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(tree)
    return found


def _quest_prop_name(prop) -> str | None:
    key = getattr(prop, "key", None)
    if key is None:
        return None
    if getattr(key, "type", "") == "Identifier":
        return key.name
    if getattr(key, "type", "") == "Literal" and isinstance(getattr(key, "value", None), str):
        return key.value
    return None


def scan_quest_data_text(path: Path) -> list[dict]:
    """Find translatable strings in quest-data JS files (e.g. *QuestData*.js).

    Looks for string literals in common quest fields: name, desc, thumbtitle,
    and string items inside objectives/exObjectives arrays. Read-only.
    """
    import esprima

    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = esprima.parseScript(text, {"range": True})
    except Exception:
        return []

    found = []
    scalar_keys = {"name", "desc", "thumbtitle", "dialog", "diary", "summary", "title"}
    array_keys = {"objectives", "exobjectives", "objtexts", "rewards_text"}

    def add_literal(value_node, kind: str):
        if getattr(value_node, "type", "") != "Literal":
            return
        value = getattr(value_node, "value", None)
        if not isinstance(value, str):
            return
        stripped = value.strip()
        if not stripped:
            return
        # Skip obvious non-translatable tokens
        if stripped.lower() in {"none", "n/a", "null", "all"}:
            return
        raw = getattr(value_node, "raw", None) or ""
        rng = getattr(value_node, "range", None)
        quote = raw[:1] if raw and raw[0] in ("'", '"') else "'"
        found.append({
            "file": path.name,
            "kind": kind,
            "text": value,
            "quote": quote,
            "source": raw,
            "start": int(rng[0]) if rng else None,
            "end": int(rng[1]) if rng else None,
            "origin": "questdata",
            "tag": "",
            "plugin": "",
            "param": "",
        })

    def walk(node):
        if isinstance(node, esprima.nodes.Node):
            if node.type == "Property":
                pname = _quest_prop_name(node)
                if pname:
                    pname_l = pname.lower()
                    if pname_l in scalar_keys:
                        add_literal(node.value, f"quest_{pname_l}")
                    elif pname_l in array_keys:
                        arr = node.value
                        if getattr(arr, "type", "") == "ArrayExpression":
                            for el in (arr.elements or []):
                                if el is None:
                                    continue
                                if getattr(el, "type", "") == "Literal":
                                    add_literal(el, "quest_objective")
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
                    "tag": current_tag,
                    "source": None,  # raw span not tracked; replaced safely in pluginscan
                    "quote": None,
                    "origin": "header",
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


def scan(root: Path, include_desc: bool = False, include_header: bool = False) -> dict:
    plugins_dir = find_plugins_dir(root)
    files = sorted(plugins_dir.glob("*.js")) if plugins_dir else []
    report = {"root": str(root), "plugins_dir": str(plugins_dir) if plugins_dir else None,
              "plugins_js": None, "files_scanned": len(files), "tags": Counter(),
              "candidates": [], "draw_candidates": [], "param_candidates": []}
    for path in files:
        header = HEADER_RE.search(path.read_text(encoding="utf-8", errors="replace"))
        if header:
            for line in header.group(0).splitlines():
                m = HEADER_LINE_RE.match(line)
                if m:
                    report["tags"][m.group(1).lower()] += 1
        if include_header:
            report["candidates"].extend(scan_header(path, include_desc=include_desc))
        report["draw_candidates"].extend(scan_code_text(path))
        if "questdata" in path.name.lower():
            report["draw_candidates"].extend(scan_quest_data_text(path))
    report["tags"] = dict(report["tags"].most_common())

    plugins_js = find_plugins_js(plugins_dir)
    if plugins_js is not None:
        report["plugins_js"] = str(plugins_js)
        report["param_candidates"].extend(scan_plugins_js(plugins_js))
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path, help="game root or plugins directory")
    ap.add_argument("--json", type=Path, help="write the full report to this JSON file")
    ap.add_argument("--include-desc", action="store_true",
                    help="also translate @desc parameter documentation (author-facing)")
    ap.add_argument("--include-header", action="store_true",
                    help="also translate @plugindesc/@help/@text editor text")
    args = ap.parse_args()

    report = scan(args.root, include_desc=args.include_desc,
                  include_header=args.include_header)
    print(f"plugins dir: {report['plugins_dir']}")
    print(f"plugins.js: {report['plugins_js']}")
    print(f"files scanned: {report['files_scanned']}")
    print("\nheader tags seen:")
    for tag, count in report["tags"].items():
        mark = "TRANSLATE" if args.include_header and (
            tag in TEXT_TAGS or (tag in DESC_TAGS and args.include_desc)) else "keep"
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
    print(f"\nplugins.js parameter candidates: {len(report['param_candidates'])}")
    for c in report["param_candidates"][:20]:
        preview = c["text"].replace("\n", " / ")[:100]
        kind = c.get("kind", "parameter")
        if kind == "param_json_text":
            jp = c.get("json_path", "")
            print(f"  [{c['plugin']} / {c['param']}] ({jp}): {preview}")
        else:
            print(f"  [{c['plugin']} / {c['param']}]: {preview}")
    if args.json:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nfull report written to {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
