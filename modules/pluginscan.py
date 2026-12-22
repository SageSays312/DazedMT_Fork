#!/usr/bin/env python3
"""Translate only selected plugin candidates into a separate workspace.

Separate from modules/rpgmakerplugin.py. Works on a project workspace:

    game_plaguins_tr/scripts/      original .js copies
    game_plaguins_tr/translated/   translated .js output

Original game files are never modified here. Publishing to the game is a
separate Sync action. Only text fields marked translatable are changed.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import traceback
from pathlib import Path

# Reuse the project's shared translation engine.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from util.paths import PROMPT_PATH, read_active_glossary  # noqa: E402
from util.source_lang import get_lang_regex  # noqa: E402
from util.translation import TranslationConfig, translateAI as sharedtranslateAI, getPricingConfig  # noqa: E402

MODEL = os.getenv("model") or ""
LANGUAGE = (os.getenv("language") or "english").capitalize()
PROMPT = PROMPT_PATH.read_text(encoding="utf-8") if PROMPT_PATH.exists() else ""
try:
    VOCAB = read_active_glossary()
except Exception:
    VOCAB = ""

WORKSPACE = "game_plaguins_tr"
SRC_DIR = "scripts"
OUT_DIR = "translated"

try:
    BATCHSIZE = getPricingConfig(MODEL).get("batchSize", 10)
except Exception:
    BATCHSIZE = 10

TRANSLATION_CONFIG = TranslationConfig(
    model=MODEL,
    language=LANGUAGE,
    prompt=PROMPT,
    vocab=VOCAB,
    langRegex=get_lang_regex(),
    batchSize=BATCHSIZE,
    maxHistory=10,
    estimateMode=False,
)

# Only these header tags carry player-facing text. Everything else is kept.
HEADER_TEXT_TAGS = ("@plugindesc", "@help", "@text")
# These are identifiers/metadata, never translated even if present.
NEVER_TRANSLATE_TAGS = (
    "@param", "@command", "@arg", "@default", "@note", "@author",
    "@version", "@type", "@url", "@base", "@orderafter", "@orderbefore",
    "@parent", "@min", "@max", "@on", "@off", "@option", "@value",
    "@filename", "@require", "@desc", "@noteparam", "@noterequire",
    "@notedir", "@notetype", "@notedata", "@title", "@date", "@target",
    "@number", "@step", "@decimals", "@dir", "@orderafter", "@orderbefore",
    "@noteParam".lower(), "@noteRequire".lower(), "@noteDir".lower(),
    "@noteType".lower(), "@noteData".lower(),
)
# Candidate `kind` values that are safe to translate.
ALLOWED_KINDS = (
    "plugindesc", "help", "text",                       # header (opt-in)
    "drawtext", "drawtextex", "drawtextwithcontrols",   # code
    "drawitemname", "addcommand", "header", "meta",
    "parameter",                                        # plugins.js parameter value
    "param_json_text",                                  # JSON-in-string plugin params
    "quest_name", "quest_desc", "quest_thumbtitle", "quest_objective",
    "quest_dialog", "quest_diary", "quest_summary", "quest_title",
)
# Candidate `kind` values that must never be translated, even if passed in.
NEVER_TRANSLATE_KINDS = (
    "command", "arg", "symbol", "param", "note", "desc", "default",
    "author", "type", "url", "parent", "option", "value",
    "noteparam", "noterequire", "notedir", "notetype", "notedata",
    "noteParam".lower(), "noteRequire".lower(), "noteDir".lower(),
    "noteType".lower(), "noteData".lower(),
    "noteParam", "noteRequire", "noteDir", "noteType", "noteData",
    "orderafter", "orderbefore", "base", "version", "on", "off",
    "min", "max", "filename", "require", "target", "title", "date",
    "number", "step", "decimals", "dir",
)

TOKENS = [0, 0]


def _workspace_root(project_root: Path) -> Path:
    return project_root / WORKSPACE


def ensure_workspace(project_root: Path) -> tuple[Path, Path]:
    """Create game_plaguins_tr/scripts and game_plaguins_tr/translated."""
    src = _workspace_root(project_root) / SRC_DIR
    out = _workspace_root(project_root) / OUT_DIR
    src.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    return src, out


def copy_in(project_root: Path, source_dir: Path, names: list[str] | None = None) -> list[Path]:
    """Copy selected .js plugins into game_plaguins_tr/scripts. Read-only source.

    ``plugins.js`` lives one level above the plugin folder and is copied when
    explicitly selected; it is never copied when ``names`` is empty.
    """
    src_root, _ = ensure_workspace(project_root)
    wanted = [Path(str(name)).name for name in (names or []) if str(name).strip()]
    copied = []
    if wanted:
        items = []
        for name in sorted(set(wanted)):
            candidate = source_dir / name
            if not candidate.is_file():
                candidate = source_dir.parent / name
            if candidate.is_file():
                items.append(candidate)
    else:
        items = [item for item in sorted(source_dir.glob("*.js")) if item.name != ".gitkeep"]
    for item in items:
        dest = src_root / item.name
        shutil.copy2(item, dest)
        copied.append(dest)
    return copied


def translate_texts(texts: list[str], filename: str = "plugin") -> tuple[list[str], int, int]:
    """Translate several strings in one batched engine call.

    Returns ``(translations, input_tokens, output_tokens)``. The shared engine
    splits the list into its configured batch size and keeps order, so a batch
    of plugin strings costs one prompt instead of one prompt per string.
    """
    values = [str(text) for text in texts]
    if not values:
        return [], 0, 0
    # Refuse to translate corrupted text
    for i, v in enumerate(values):
        if "�" in v:
            raise ValueError(f"Refusing to translate text containing replacement character (U+FFFD) at index {i}")
    # Protect newlines from being mangled
    _NL_PH = "<<<NL>>>"
    protected = [v.replace("\n", _NL_PH) for v in values]
    resp = sharedtranslateAI(
        text=protected,
        history="",
        config=TRANSLATION_CONFIG,
        filename=filename,
    )
    result = resp[0]
    if not isinstance(result, list) or len(result) != len(values):
        got = len(result) if isinstance(result, list) else type(result).__name__
        raise ValueError(f"expected {len(values)} translations, got {got}")
    restored = [str(item).replace(_NL_PH, "\n") for item in result]
    return restored, int(resp[1][0]), int(resp[1][1])


def _batch_size() -> int:
    try:
        size = int(getattr(TRANSLATION_CONFIG, "batchSize", 10) or 10)
    except (TypeError, ValueError):
        size = 10
    return max(1, size)


def _refresh_vocab(game_root: Path | None = None) -> None:
    """Reload the glossary and system prompt so edits/game skills apply
    without restarting the app.

    The prompt uses the same pipeline as dialog translation
    (util.skills.load_system_prompt): data/skills/system.md with
    {SOURCE_LANG}/{TARGET_LANG} rendered, plus the per-game overlays
    (.dazedtl/skills/game.md Translation Frame, quirks.md, custom *.md)
    when a game root is known (argument or DAZED_GAME_ROOT).
    """
    try:
        if game_root is not None:
            from util.paths import read_game_glossary
            glossary = read_game_glossary(game_root)
        else:
            glossary = read_active_glossary()
        TRANSLATION_CONFIG.vocab = glossary
    except Exception:
        pass
    try:
        from util.skills import load_system_prompt
        TRANSLATION_CONFIG.prompt = load_system_prompt(game_root)
    except Exception:
        pass


def translate_selected(project_root: Path, selected: list[dict], estimate: bool = False,
                       progress=None, game_root: Path | None = None,
                       file_event=None, log=None) -> dict:
    """Translate only selected translatable candidates. Nothing else changes.

    selected: list of {"file","kind","text","quote","source","field","tag",
                       "arg_index","origin","start","end"}.
    progress: optional ``fn(done, total, message)`` called after each batch.
    file_event: optional ``fn(filename, status, detail)`` for per-file run-view
                updates (Translating/Done/Failed/Skipped) used by the GUI.
    log: optional ``fn(line)`` receiving the same debug lines that are printed
         to stdout and written to plugins_translate_debug.log.

    Safe write-back:
      * only explicitly translatable kinds are considered;
      * @command/@note/@desc/@default/@author/@type/@url/@parent/@option/@value/
        @param/@arg and other metadata tags are never touched;
      * replacements are made only inside the exact chosen literal/field, never
        by a blind first `text.replace`;
      * quote type (' vs ") is preserved for JS string literals;
      * output JS is validated with `esprima.parseScript` before writing;
      * originals are backed up to `name.js.orig`;
      * writes are atomic (`tmp` + `os.replace`);
      * `estimate=True` writes nothing (no workspace, no .orig, no output).
    """
    _refresh_vocab(game_root)
    root = _workspace_root(project_root)
    src_root = root / SRC_DIR
    out_root = root / OUT_DIR
    if not estimate:
        src_root, out_root = ensure_workspace(project_root)
    result = {"translated": 0, "skipped": 0, "tokens": [0, 0], "files": {}, "errors": []}

    def _file_event(name: str, status: str, detail: str = "") -> None:
        """Best-effort per-file status callback for the GUI run view."""
        if file_event is not None:
            try:
                file_event(name, status, detail)
            except Exception:
                pass

    def _debug_log(line: str) -> None:
        """Best-effort mirror of debug lines for the GUI log panel."""
        if log is not None:
            try:
                log(line)
            except Exception:
                pass

    by_file: dict[str, list[dict]] = {}
    for cand in selected:
        kind = str(cand.get("kind", "")).lower()
        tag = _normalize_tag(str(cand.get("tag", "")))
        origin = str(cand.get("origin", "")).lower()
        # Never translate identifiers/metadata.
        if tag in NEVER_TRANSLATE_TAGS:
            result["skipped"] += 1
            continue
        if kind in NEVER_TRANSLATE_KINDS:
            result["skipped"] += 1
            continue
        # @command / @note / @desc / @default / @author / @type / @url /
        # @parent / @option / @value / @param / @arg are not plugin-text kinds.
        if kind not in ALLOWED_KINDS:
            result["skipped"] += 1
            continue
        # Header candidates must be one of the three translatable tags.
        if origin == "header" and tag not in HEADER_TEXT_TAGS:
            result["skipped"] += 1
            continue
        if not cand.get("file"):
            result["skipped"] += 1
            continue
        if not str(cand.get("text", "")).strip():
            result["skipped"] += 1
            continue
        by_file.setdefault(str(cand["file"]), []).append(cand)

    total = sum(len(cands) for cands in by_file.values())
    done = 0

    def advance(count: int, name: str) -> None:
        nonlocal done
        done = min(total, done + count)
        if progress is not None:
            progress(done, total, f"{name}: {done}/{total}")

    if progress is not None:
        progress(0, total, "Preparing translation…")

    for name, cands in by_file.items():
        src_path = src_root / name
        if not src_path.is_file():
            result["errors"].append(f"missing source {name}")
            _file_event(name, "Failed", "missing source file")
            advance(len(cands), name)
            continue
        try:
            original = src_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            result["errors"].append(f"{name}: {exc}")
            _file_event(name, "Failed", str(exc))
            advance(len(cands), name)
            continue

        # Never emit broken JS. If the original isn't parseable standalone,
        # leave it untouched; header-only scanning may still have reported it.
        ok, err = _js_valid(original)
        if not ok:
            msg = f"{name}: original JS is not parseable; left unchanged"
            if err:
                msg += f" ({err})"
            result["errors"].append(msg)
            _file_event(name, "Skipped", "original JS is not parseable")
            if not estimate:
                out_path = out_root / name
                _atomic_write(out_path, original)
                result["files"][name] = str(out_path)
            advance(len(cands), name)
            continue

        if estimate:
            result["translated"] += len(cands)
            _file_event(name, "Done", f"{len(cands)} string(s) estimated")
            advance(len(cands), name)
            continue

        text = original
        changed = 0
        # Apply replacements from last span to first so earlier offsets stay
        # valid. Fall back to exact literal matching only when no span is known.
        edits: list[tuple[int, int, str, str, str]] = []  # start,end,replacement,kind,preview
        # JSON-in-string parameters: (start, end, quote) -> [(json_path, translated), ...]
        json_groups: dict[tuple[int, int, str], list] = {}
        batch_size = _batch_size()
        file_done = 0
        t_before = result["translated"]
        s_before = result["skipped"]
        e_before = len(result["errors"])
        _file_event(name, "Translating", f"0/{len(cands)}")

        for offset in range(0, len(cands), batch_size):
            chunk = cands[offset:offset + batch_size]
            values = [str(cand.get("text", "")) for cand in chunk]
            # Report before the request so the UI shows the batch in flight and
            # cancellation can take effect between batches (not mid-request).
            if progress is not None:
                progress(
                    done, total,
                    f"{name}: translating {offset + 1}–{offset + len(chunk)} of {total}…",
                )
            try:
                preview_send = [str(v)[:120].replace("\n", "\\n") for v in values[:5]]
                log_line = f"[pluginscan] send to API ({name}, chunk {offset//batch_size + 1}, {len(values)} items): {preview_send}{' ...' if len(values) > 5 else ''}"
                print(log_line)
                _debug_log(log_line)
                try:
                    log_path = _workspace_root(project_root) / "plugins_translate_debug.log"
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(log_path, "a", encoding="utf-8") as lf:
                        lf.write(log_line + "\n")
                        lf.write(f"=== SEND FULL ({name} chunk {offset//batch_size + 1}) ===\n")
                        for i, v in enumerate(values):
                            lf.write(f"{i+1:04d}: {v}\n")
                except Exception:
                    pass
                translations, tin, tout = translate_texts(values, filename=name)
                preview_recv = [str(t)[:120].replace("\n", "\\n") for t in translations[:5]]
                log_line2 = f"[pluginscan] recv from API: {preview_recv}{' ...' if len(translations) > 5 else ''}"
                print(log_line2)
                _debug_log(log_line2)
                try:
                    with open(log_path, "a", encoding="utf-8") as lf:
                        lf.write(log_line2 + "\n")
                        lf.write(f"=== RECV FULL ({name} chunk {offset//batch_size + 1}) ===\n")
                        for i, t in enumerate(translations):
                            lf.write(f"{i+1:04d}: {t}\n")
                except Exception:
                    pass
            except Exception as exc:  # keep this chunk unchanged on any failure
                result["errors"].append(f"{name}: {exc}")
                result["skipped"] += len(chunk)
                _debug_log(f"[pluginscan] ❌ {name}: {exc}")
                advance(len(chunk), name)
                file_done += len(chunk)
                _file_event(name, "Translating", f"{file_done}/{len(cands)}")
                continue
            result["tokens"][0] += tin
            result["tokens"][1] += tout

            for cand, value, translated in zip(chunk, values, translations):
                if not translated or translated == value:
                    result["skipped"] += 1
                    continue

                origin = str(cand.get("origin", "")).lower()
                tag = _normalize_tag(str(cand.get("tag", "")))
                source = cand.get("source")
                quote = cand.get("quote") or "'"
                if quote not in ("'", '"'):
                    quote = "'"

                kind_str = str(cand.get("kind", origin or "code"))
                preview = (value[:60] + "...") if len(value) > 60 else value

                if kind_str == "param_json_text" and origin == "plugins":
                    # JSON-in-string parameter: every text inside one parameter
                    # shares the literal's span, so collect them and rebuild the
                    # whole parameter after batching (see _rebuild_json_param_literal)
                    # instead of emitting one literal edit per text.
                    json_path = str(cand.get("json_path", ""))
                    lit_start = cand.get("start")
                    lit_end = cand.get("end")
                    source_s = source if isinstance(source, str) else ""
                    if (json_path and lit_start is not None and lit_end is not None
                            and source_s
                            and text[int(lit_start):int(lit_end)] == source_s):
                        json_groups.setdefault(
                            (int(lit_start), int(lit_end), quote), []
                        ).append((json_path, translated))
                    else:
                        result["skipped"] += 1
                        _debug_log(
                            f"[pluginscan] JSON param span mismatch ({json_path}); skipped")
                    continue

                if origin == "header" or (not source and tag in HEADER_TEXT_TAGS):
                    span = _find_header_field_span(text, tag, value)
                    if span is None:
                        result["skipped"] += 1
                        continue
                    start, end, raw_field = span
                    # Replace only the field value, not the tag, not other fields.
                    replacement = _replace_value_in_raw_field(raw_field, value, translated)
                    edits.append((start, end, replacement, kind_str, preview))
                    result["translated"] += 1
                    changed += 1
                    continue

                # Code string literal. `source` is the original literal verbatim
                # (e.g. "'Hello'" or '"Hello"'). Prefer exact `start`/`end` offsets
                # from the JS parser; otherwise find the exact literal in source.
                source_s = source if isinstance(source, str) else ""
                lit_start = cand.get("start")
                lit_end = cand.get("end")
                if not source_s:
                    source_s = _quote(quote, value)
                span = _find_literal_span(text, source_s, value, quote,
                                          lit_start, lit_end)
                if span is None:
                    result["skipped"] += 1
                    continue
                start, end = span
                replacement = _quote(quote, translated)
                edits.append((start, end, replacement, kind_str, preview))
                result["translated"] += 1
                changed += 1

            advance(len(chunk), name)
            file_done += len(chunk)
            _file_event(name, "Translating", f"{file_done}/{len(cands)}")

        # Rebuild JSON-in-string parameters: one edit per parameter literal,
        # re-serializing the parsed JSON with the translated texts in place.
        for (jstart, jend, jquote), jitems in json_groups.items():
            replacement, applied, failed = _rebuild_json_param_literal(
                text, jstart, jend, jquote, jitems)
            if replacement is None:
                msg = (f"{name}: JSON parameter rebuild failed "
                       f"({'; '.join(str(f) for f in failed[:3])})")
                result["errors"].append(msg)
                result["skipped"] += len(jitems)
                _debug_log(f"[pluginscan] ❌ {msg}")
                continue
            if failed:
                _debug_log(f"[pluginscan] {name}: unresolved JSON paths: {failed}")
            edits.append((jstart, jend, replacement, "param_json_text",
                          f"{applied} JSON text(s) rebuilt"))
            result["translated"] += applied
            result["skipped"] += len(failed)
            changed += applied

        if edits:
            # Defence: never apply two edits to the same/overlapping span. Such
            # duplicates used to corrupt output when a candidate had no parser
            # offsets and both resolved to the first identical literal.
            edits.sort(key=lambda e: e[0])
            safe_edits = []
            overlap_skipped = 0
            for edit in edits:
                if safe_edits and edit[0] < safe_edits[-1][1]:
                    overlap_skipped += 1
                    continue
                safe_edits.append(edit)
            if overlap_skipped:
                result["translated"] -= overlap_skipped
                changed -= overlap_skipped
                result["skipped"] += overlap_skipped
                print(f"[pluginscan] skipped {overlap_skipped} overlapping edit(s) for {name}")
            edits = safe_edits[::-1]
            new_text = text
            for start, end, replacement, k, p in edits:
                new_text = new_text[:start] + replacement + new_text[end:]
            if new_text != text:
                ok, err = _js_valid(new_text)
                if not ok:
                    msg = f"{name}: translated JS failed validation; left unchanged"
                    if err:
                        msg += f" ({err})"
                    bad = []
                    bad_details = []
                    for start, end, replacement, k2, p2 in edits[:40]:
                        test = text[:start] + replacement + text[end:]
                        ok1, _ = _js_valid(test)
                        if not ok1:
                            rep_preview = (replacement[:80] + "...") if len(replacement) > 80 else replacement
                            bad.append(f"{k2}: {p2!r}")
                            bad_details.append((k2, p2, rep_preview))
                            if len(bad) >= 3:
                                break
                    if bad:
                        msg += f" (suspect: {'; '.join(bad)})"
                        # Extra verbose log for debugging
                        try:
                            log_path = _workspace_root(project_root) / "plugins_translate_debug.log"
                            log_path.parent.mkdir(parents=True, exist_ok=True)
                            with open(log_path, "a", encoding="utf-8") as lf:
                                lf.write(f"=== VALIDATION FAILED ({name}) ===\n")
                                if err:
                                    lf.write(f"esprima: {err}\n")
                                for i, (bk, bp, br) in enumerate(bad_details, 1):
                                    lf.write(f"  suspect#{i} kind={bk}\n")
                                    lf.write(f"    original~: {bp!r}\n")
                                    lf.write(f"    replacement~: {br!r}\n")
                        except Exception:
                            pass
                        print(f"[pluginscan] VALIDATION FAILED for {name}: {err or 'unknown'}; suspects: {bad_details}")
                    # Keep the rejected build for inspection: game_plaguins_tr/_invalid/<name>
                    try:
                        invalid_dir = _workspace_root(project_root) / "_invalid"
                        invalid_path = invalid_dir / name
                        _atomic_write(invalid_path, new_text)
                        msg += f" (saved rejected build: {invalid_path})"
                    except Exception as exc:
                        print(f"[pluginscan] could not save rejected build for {name}: {exc}")
                    result["errors"].append(msg)
                    result["translated"] -= changed
                    new_text = original
                    changed = 0
                text = new_text

        out_path = out_root / name
        if changed:
            backup = out_root / (name + ".orig")
            if not backup.exists():
                _atomic_write(backup, original)
            _atomic_write(out_path, text)
        else:
            # Still emit an unchanged copy; never write invalid JS.
            _atomic_write(out_path, original)
        result["files"][name] = str(out_path)
        ft = result["translated"] - t_before
        fs = result["skipped"] - s_before
        fe = len(result["errors"]) - e_before
        if fe:
            _file_event(name, "Failed",
                        f"{ft} translated, {fs} skipped, {fe} error(s)")
        else:
            _file_event(name, "Done", f"{ft} translated, {fs} skipped")

    return result


def _normalize_tag(tag: str) -> str:
    t = (tag or "").strip().lower()
    if t and not t.startswith("@"):
        t = "@" + t
    return t


def _js_valid(text: str):
    """True if `text` parses as a standalone JS script via esprima."""
    try:
        import esprima
        esprima.parseScript(text)
        return True, None
    except Exception as exc:
        return False, str(exc)[:500]


def _atomic_write(path: Path, text: str) -> None:
    """Write atomically. Never partially write output."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


_HEADER_RE = re.compile(r"/\*:.*?\*/", re.DOTALL)
_HEADER_TAG_RE = re.compile(r"^\s*\*?\s*(@[A-Za-z]+)\s*(.*)$")
_NEXT_HEADER_TAG_RE = re.compile(r"(?m)^\s*\*?\s*@[A-Za-z]+")


def _find_header_field_span(text: str, tag: str, value: str):
    """Locate `value` inside `tag`'s field in the RPG Maker header comment.

    Returns (start, end, raw_field) covering only the field value after the
    tag, leaving the `@tag`, surrounding comment `*`, and `*/` intact.
    Returns None if not found. `value` must match scanner-normalized content.
    """
    m = _HEADER_RE.search(text)
    if not m:
        return None
    header_start = m.start()
    header_end = m.end()
    body = text[header_start:header_end]
    tag_lower = tag.lower()
    offset = 0
    for raw_line in body.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        lm = _HEADER_TAG_RE.match(line)
        if lm and lm.group(1).lower() == tag_lower:
            rest = (lm.group(2) or "").strip()
            rest_start = lm.start(2)
            rest_end = lm.end(2)
            tag_line_start = header_start + offset
            tag_line_end = tag_line_start + len(line)
            field_rest_start = tag_line_start + rest_start
            next_tag = _NEXT_HEADER_TAG_RE.search(body, offset + len(line))
            next_start = header_start + next_tag.start() if next_tag else header_end - 2
            field_end = min(next_start, header_end - 2)
            if field_end < field_rest_start:
                field_end = field_rest_start
            raw_field = text[field_rest_start:field_end]
            # Verify normalized value matches scanner output.
            if _scanner_field_value(raw_field, rest) == value:
                return field_rest_start, field_end, raw_field
            if _scanner_field_value(raw_field, rest).strip() == value.strip():
                return field_rest_start, field_end, raw_field
        offset += len(raw_line)
    return None


def _scanner_field_value(raw_field: str, rest: str) -> str:
    """Rebuild scanner-normalized field value (same as scan_header)."""
    lines: list[str] = []
    first = True
    # first line is `rest` after tag
    lines.append((rest or "").strip())
    first = False
    for raw_line in raw_field.splitlines()[1:]:
        line = raw_line.strip()
        if line.startswith("*"):
            line = line[1:].strip()
        if line and line != "/":
            lines.append(line)
    value = "\n".join(lines).strip()
    value = value.rstrip("/").strip()
    return value


_HEADER_COMMENT_PREFIX_RE = re.compile(r"^(\s*\*\s?)")
_HEADER_LEADING_SPACE_RE = re.compile(r"^(\s*)")


def _header_line_parts(line: str, first: bool) -> tuple[str, str]:
    """Split a raw header line into (prefix, text) keeping comment styling."""
    if first:
        match = _HEADER_LEADING_SPACE_RE.match(line)
    else:
        match = _HEADER_COMMENT_PREFIX_RE.match(line)
        if match is None:
            match = _HEADER_LEADING_SPACE_RE.match(line)
    return match.group(1), line[match.end():]


def _header_line_is_content(line: str, first: bool) -> bool:
    """True if the scanner would keep this line as field text."""
    text = _header_line_parts(line, first)[1].strip()
    return bool(text) and text != "/"


def _replace_value_in_raw_field(raw_field: str, old_value: str, new_value: str) -> str:
    """Rebuild `@tag` field text while preserving the comment structure.

    Only the field value changes. The leading blank line (when the tag has no
    inline value), the ` * ` continuation style, and trailing blank comment
    lines such as the one before `*/` are kept byte-for-byte.
    """
    if not raw_field:
        return new_value
    crlf = "\r\n" in raw_field
    body = raw_field.replace("\r\n", "\n")
    trailing_newline = body.endswith("\n")
    core = body[:-1].split("\n") if trailing_newline else body.split("\n")
    if not core:
        return new_value

    content_indices = [
        i for i, line in enumerate(core)
        if _header_line_is_content(line, i == 0)
    ]
    if not content_indices:
        return raw_field
    first_content = content_indices[0]
    last_content = content_indices[-1]

    leading = core[:first_content]
    trailing = core[last_content + 1:]

    first_prefix = _header_line_parts(core[first_content], first_content == 0)[0]

    # Match the continuation prefix already used by the source when possible.
    continuation = " * "
    for i in content_indices[1:]:
        prefix = _header_line_parts(core[i], False)[0]
        continuation = prefix if prefix.strip() else " * "
        break

    new_lines = new_value.split("\n") if new_value != "" else [""]
    rebuilt = list(leading)
    rebuilt.append(first_prefix + new_lines[0])
    rebuilt.extend(continuation + line for line in new_lines[1:])
    rebuilt.extend(trailing)

    text = "\n".join(rebuilt)
    if trailing_newline:
        text += "\n"
    return text.replace("\n", "\r\n") if crlf else text


def _find_literal_span(text: str, source: str, value: str, quote: str,
                       start, end):
    """Find exact JS string-literal span. Returns (start,end) or None.

    Prefer parser-provided offsets. Otherwise find exact `source`; if `source`
    missing, find `_quote(quote, value)`. Never a blind replace.
    """
    if start is not None and end is not None:
        try:
            s = int(start); e = int(end)
        except (TypeError, ValueError):
            s = -1; e = -1
        if 0 <= s <= e <= len(text) and text[s:e] == source:
            return s, e
    if source:
        # exact `source` literal; prefer occurrences inside string tokens
        span = _find_string_token_span(text, source)
        if span is not None:
            return span
        pos = text.find(source)
        if pos != -1:
            return pos, pos + len(source)
    # last-resort exact quoted literal
    q = _quote(quote, value)
    pos = text.find(q)
    if pos != -1:
        return pos, pos + len(q)
    return None


def _find_string_token_span(text: str, source: str):
    """Find `source` as a string token using esprima tokens. Returns (s,e)."""
    try:
        import esprima
        tree = esprima.parseScript(text, tokens=True)
    except Exception:
        return None
    tokens = getattr(tree, "tokens", None) or []
    for tok in tokens:
        raw = getattr(tok, "raw", None) or getattr(tok, "value", None)
        rng = getattr(tok, "range", None)
        ttype = getattr(tok, "type", "") or ""
        if raw == source and rng and len(rng) == 2:
            if "String" in ttype or "Literal" in ttype or "string" in str(ttype).lower():
                return int(rng[0]), int(rng[1])
    return None


def _quote(q: str, value: str) -> str:
    """Re-quote a JS string literal, escaping what would break it."""
    if q not in ("'", '"'):
        q = "'"
    inner = value.replace("\\", "\\\\").replace(q, "\\" + q)
    # Escape control/newline chars that would break JS string literals.
    inner = (inner
             .replace("\r\n", "\\n")
             .replace("\r", "\\n")
             .replace("\n", "\\n")
             .replace("\t", "\\t")
             .replace("\u2028", "\\u2028")
             .replace("\u2029", "\\u2029"))
    # Escape other C0 control chars (except already handled)
    out = []
    for ch in inner:
        o = ord(ch)
        if o < 0x20 and ch not in ("\n", "\t"):  # \n and \t already handled
            out.append(f"\\x{o:02x}")
        else:
            out.append(ch)
    return q + "".join(out) + q


# ---------------- JSON-in-string parameter rebuild ----------------
# All texts inside one plugins.js JSON parameter share the parameter literal's
# span, so per-candidate literal replacement would collapse the whole parameter
# into a single string. Instead, translated texts are collected per literal and
# the parsed JSON is re-serialized with the translations in place — one edit
# per parameter, validated like every other edit.

_JSON_SEP = (",", ":")
_JSON_PATH_TOKEN_RE = re.compile(r"\[(\d+)\]|([^.\[\]]+)")


def _parse_json_path(path: str) -> list:
    """Parse a scanner ``json_path`` into ``[('idx', i) | ('key', name), ...]``.

    Grammar produced by ``scripts/scan_plugins``: list indices as ``[i]``,
    dict keys as ``.key`` (bare at the JSON root). Keys never contain ``.``,
    ``[`` or ``]``.
    """
    toks = []
    for m in _JSON_PATH_TOKEN_RE.finditer(path or ""):
        if m.group(1) is not None:
            toks.append(("idx", int(m.group(1))))
        else:
            toks.append(("key", m.group(2)))
    return toks


def _json_step(container, kind, name, rest, new_text) -> bool:
    """Apply one path segment inside ``container`` (mutated in place)."""
    if kind == "idx":
        if not isinstance(container, list) or not (0 <= name < len(container)):
            return False
        child = container[name]
    else:
        if not isinstance(container, dict) or name not in container:
            return False
        child = container[name]
    new_child, ok = _set_json_text(child, rest, new_text)
    if not ok:
        return False
    if kind == "idx" and not rest and isinstance(child, str):
        # arrayjson element slots are JSON-encoded strings; keep the encoding.
        try:
            if isinstance(json.loads(child), str):
                new_child = json.dumps(new_text, ensure_ascii=False)
        except Exception:
            pass
    container[name] = new_child
    return True


def _set_json_text(node, toks, new_text):
    """Return ``(replacement, ok)`` for the text slot at ``toks`` in ``node``.

    String-wrapped JSON containers (struct/arraystruct/arrayjson slots) are
    parsed, mutated and re-serialized, so ``replacement`` is exactly what the
    parent slot must store.
    """
    if not toks:
        return new_text, True
    kind, name = toks[0]
    if isinstance(node, str):
        try:
            inner = json.loads(node)
        except Exception:
            return node, False
        if not isinstance(inner, (dict, list)):
            return node, False
        if _json_step(inner, kind, name, toks[1:], new_text):
            return json.dumps(inner, ensure_ascii=False, separators=_JSON_SEP), True
        return node, False
    if _json_step(node, kind, name, toks[1:], new_text):
        return node, True
    return node, False


def _decode_js_string_literal(raw: str):
    """Decode a JS string literal to its value using esprima."""
    import esprima
    tree = esprima.parseScript("var __dazedtl_json_probe = " + raw + ";")
    init = tree.body[0].declarations[0].init
    if getattr(init, "type", "") != "Literal":
        return None
    return init.value


def _rebuild_json_param_literal(text: str, start: int, end: int, quote: str,
                                items: list):
    """Rebuild one plugins.js JSON parameter literal with translated texts.

    ``items`` is a list of ``(json_path, translated_text)``. Returns
    ``(replacement_literal, applied_count, failed_paths)``; ``replacement``
    is ``None`` when nothing could be applied (caller leaves the file alone).
    """
    raw = text[start:end]
    try:
        value = _decode_js_string_literal(raw)
    except Exception as exc:
        return None, 0, [f"decode failed: {exc}"]
    if not isinstance(value, str):
        return None, 0, ["parameter value is not a string"]
    try:
        structure = json.loads(value)
    except Exception as exc:
        return None, 0, [f"parameter JSON parse failed: {exc}"]
    applied = 0
    failed = []
    for json_path, new_text in items:
        toks = _parse_json_path(json_path)
        if not toks:
            failed.append(json_path)
            continue
        node, ok = _set_json_text(structure, toks, new_text)
        if ok:
            structure = node
            applied += 1
        else:
            failed.append(json_path)
    if not applied:
        return None, 0, failed
    try:
        new_value = json.dumps(structure, ensure_ascii=False, separators=_JSON_SEP)
    except Exception as exc:
        return None, 0, [f"re-serialize failed: {exc}"]
    return _quote(quote, new_value), applied, failed


def _game_destination(game_plugins_dir: Path, name: str) -> Path:
    """Where a translated workspace file belongs in the game."""
    if name == "plugins.js":
        return game_plugins_dir.parent / name
    return game_plugins_dir / name


def sync_to_game(project_root: Path, game_plugins_dir: Path, names: list[str] | None = None,
                 backup: bool = True) -> dict:
    """Copy translated plugins from workspace into the game plugins folder."""
    _, out_root = ensure_workspace(project_root)
    wanted = set(names or [])
    synced = 0
    for item in sorted(out_root.glob("*.js")):
        if wanted and item.name not in wanted:
            continue
        dest = _game_destination(game_plugins_dir, item.name)
        if backup and dest.exists():
            bak = dest.with_name(dest.name + ".orig")
            if not bak.exists():
                shutil.copy2(dest, bak)
        shutil.copy2(item, dest)
        synced += 1
    return {"synced": synced}
