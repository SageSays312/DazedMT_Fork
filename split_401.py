#!/usr/bin/env python3
"""
Разбивает длинные 401-строки (> MAX_LEN видимых символов) в Map*.json
на несколько последовательных 401-команд.

Использование:
    python split_401.py <папка> [--dry-run] [--max-len N]

Примеры:
    python split_401.py ./data
    python split_401.py ./data --dry-run
    python split_401.py ./data --max-len 50
"""
import json
import re
import sys
import shutil
from pathlib import Path

MAX_LEN = 55
# \C[3], \I[194], \N[1], \V[1], \FS[20], а также \G \. \| \! \$ \> \< \^ \{ \} \\
ESCAPE_RE = re.compile(r'\\(?:[A-Za-z]+\[\d+\]|[^A-Za-z0-9\s])')


def visible_len(s: str) -> int:
    return len(ESCAPE_RE.sub('', s))


def visible_index_map(s: str):
    """Список actual-индексов каждого видимого символа в строке."""
    result = []
    i = 0
    while i < len(s):
        m = ESCAPE_RE.match(s, i)
        if m:
            i = m.end()
        else:
            result.append(i)
            i += 1
    return result


def split_long(s: str, max_len: int = MAX_LEN):
    """Возвращает список кусков, каждый с visible_len <= max_len."""
    parts = []
    while visible_len(s) > max_len:
        split_idx = -1
        vis_before = 0
        i = 0
        while i < len(s):
            m = ESCAPE_RE.match(s, i)
            if m:
                i = m.end()
                continue
            if s[i] == ' ' and 0 < vis_before <= max_len:
                split_idx = i
            vis_before += 1
            i += 1

        if split_idx <= 0:
            # нет пробелов — режем жёстко по max_len-му видимому символу
            positions = visible_index_map(s)
            split_idx = positions[max_len] if max_len < len(positions) else len(s)

        parts.append(s[:split_idx])
        s = s[split_idx:].lstrip(' \t')

    if s:
        parts.append(s)
    return parts


def process_page(page: dict, max_len: int) -> bool:
    cmds = page.get('list')
    if not cmds:
        return False
    changed = False
    i = 0
    while i < len(cmds):
        cmd = cmds[i]
        if isinstance(cmd, dict) and cmd.get('code') == 401:
            params = cmd.get('parameters') or []
            if params and isinstance(params[0], str) and visible_len(params[0]) > max_len:
                parts = split_long(params[0], max_len)
                if len(parts) > 1:
                    params[0] = parts[0]
                    new_cmds = [
                        {
                            "code": 401,
                            "indent": cmd.get('indent', 0),
                            "parameters": [p],
                        }
                        for p in parts[1:]
                    ]
                    cmds[i + 1:i + 1] = new_cmds
                    changed = True
                    i += len(new_cmds)
        i += 1
    return changed


def process_file(path: Path, max_len: int, dry_run: bool) -> bool:
    with open(path, 'r', encoding='utf-8-sig') as f:
        data = json.load(f)

    changed = False
    for ev in data.get('events', []) or []:
        if not ev:
            continue
        for pg in ev.get('pages', []) or []:
            if process_page(pg, max_len):
                changed = True

    if not changed:
        return False

    if dry_run:
        return True

    bak = path.with_suffix(path.suffix + '.bak')
    if not bak.exists():
        shutil.copy2(path, bak)

    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return True


def main():
    args = sys.argv[1:]
    dry_run = '--dry-run' in args
    max_len = MAX_LEN
    if '--max-len' in args:
        idx = args.index('--max-len')
        try:
            max_len = int(args[idx + 1])
            del args[idx:idx + 2]
        except (IndexError, ValueError):
            print('Ошибка: --max-len требует целое число')
            return

    args = [a for a in args if not a.startswith('--')]
    root = Path(args[0]) if args else Path('.')

    files = [p for p in sorted(root.rglob('Map*.json')) if not p.name.endswith('.bak')]
    if not files:
        print(f'Не найдено Map*.json в {root.resolve()}')
        return

    changed = 0
    for p in files:
        try:
            if process_file(p, max_len, dry_run):
                changed += 1
                print(f'{"[DRY]" if dry_run else "  OK"} {p}')
        except Exception as e:
            print(f'FAIL {p}: {e}')

    print(f'\nГотово. Изменено файлов: {changed} из {len(files)}')


if __name__ == '__main__':
    main()