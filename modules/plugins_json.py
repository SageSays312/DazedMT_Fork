"""Helpers for translating JSON-encoded plugin parameters in plugins.js.

Handles cases like Dhoom plugins' Background Texts: a JSON string whose value is
an array of JSON strings (each containing objects with "text" fields), or other
nested JSON-in-string structures.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional


def _has_mojibake_or_bad_chars(s: str) -> bool:
    if not isinstance(s, str):
        return False
    # Unicode replacement character often indicates broken decoding
    if "\ufffd" in s:
        return True
    # Common mojibake sequences from Windows-1251/UTF-8 mix (Cyrillic) appearing as 'Р'+'Ñ' artifacts in some cases
    # But easier: if we see many replacement chars or long runs of control chars (except \n \r \t)
    bad_controls = sum(1 for ch in s if ord(ch) < 32 and ch not in ("\n", "\r", "\t"))
    if bad_controls > 2:
        return True
    return False


def transform_json_param_value_with_map(value: str, replacements: Dict[str, str]) -> Optional[str]:
    """Replace translatable fields (by key name substrings) whose values are in replacements.

    replacements maps old_text -> new_text. Returns new JSON string if anything changed.
    Returns None if the result looks corrupted (mojibake/control chars) or JSON is invalid.
    """
    # Safety: refuse if replacements contain bad chars
    for old, new in replacements.items():
        if _has_mojibake_or_bad_chars(new):
            return None

    _KEY_SUBSTRINGS = ("text", "texts", "value", "desc", "description", "label", "title", "message", "content", "hint", "tooltip")
    try:
        data = json.loads(value)
    except Exception:
        return None

    changed = False

    def _walk_list(lst):
        nonlocal changed
        out_list = []
        for el in lst:
            if isinstance(el, str):
                try:
                    inner = json.loads(el)
                except Exception:
                    out_list.append(el)
                    continue
                new_inner = _walk_obj(inner)
                if new_inner != inner:
                    out_list.append(json.dumps(new_inner, ensure_ascii=False, separators=(",", ":")))
                else:
                    out_list.append(el)
            elif isinstance(el, dict):
                out_list.append(_walk_obj(el))
            elif isinstance(el, list):
                out_list.append(_walk_list(el))
            else:
                out_list.append(el)
        return out_list

    def _walk_obj(obj):
        nonlocal changed
        if not isinstance(obj, dict):
            return obj
        out = {}
        for k, v in obj.items():
            kl = k.lower()
            if "texture" in kl:
                out[k] = v
                continue
            is_trans_key = kl in _KEY_SUBSTRINGS or any(sub in kl for sub in _KEY_SUBSTRINGS)
            if is_trans_key:
                if isinstance(v, str):
                    if v in replacements and replacements[v] != v:
                        out[k] = replacements[v]
                        changed = True
                    else:
                        out[k] = v
                elif isinstance(v, list):
                    new_list = []
                    for item in v:
                        if isinstance(item, str):
                            if item in replacements and replacements[item] != item:
                                new_list.append(replacements[item])
                                changed = True
                            else:
                                new_list.append(item)
                        elif isinstance(item, dict):
                            new_list.append(_walk_obj(item))
                        elif isinstance(item, list):
                            new_list.append(_walk_list(item))
                        else:
                            new_list.append(item)
                    out[k] = new_list
                elif isinstance(v, dict):
                    out[k] = _walk_obj(v)
                else:
                    out[k] = v
            else:
                if isinstance(v, dict):
                    out[k] = _walk_obj(v)
                elif isinstance(v, list):
                    out[k] = _walk_list(v)
                else:
                    out[k] = v
        return out

    new_data = _walk_obj(data) if isinstance(data, dict) else _walk_list(data) if isinstance(data, list) else data
    if not changed:
        return None
    try:
        result = json.dumps(new_data, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return None
    # Final safety check: no replacement char in output
    if "\ufffd" in result:
        return None
    return result