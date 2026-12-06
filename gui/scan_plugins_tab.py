#!/usr/bin/env python3
"""Scan Plugins tab: find translatable strings, translate selected, sync to game."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from PyQt5.QtCore import QSettings, QThread, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar,
    QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from gui.ui_components import PageHeader
from gui.theme import Spacing
from util.paths import APP_NAME, ORG_NAME

# scripts/scan_plugins.py lives in the repo root.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


class _TranslationCancelled(Exception):
    """Raised from the progress callback when the user cancels translation."""


class _TranslateWorker(QThread):
    """Translate selected plugin strings without freezing the GUI."""

    progress = pyqtSignal(int, int, str)
    done = pyqtSignal(dict)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(self, project_root: Path, selected: list[dict],
                 game_root: Path | None = None):
        super().__init__()
        self._project_root = Path(project_root)
        self._selected = list(selected)
        self._game_root = Path(game_root) if game_root else None

    def run(self):
        import modules.pluginscan as pluginscan

        old_cwd = os.getcwd()

        def report(done, total, message):
            if self.isInterruptionRequested():
                raise _TranslationCancelled()
            self.progress.emit(int(done), int(total), str(message))

        try:
            os.chdir(str(self._project_root))
            result = pluginscan.translate_selected(
                self._project_root, self._selected, progress=report,
                game_root=self._game_root,
            )
            self.done.emit(result)
        except _TranslationCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            try:
                os.chdir(old_cwd)
            except OSError:
                pass


def _find_plugins_dir(root: Path) -> Path | None:
    root = root.expanduser().resolve()
    for candidate in (root / "www" / "js" / "plugins", root / "js" / "plugins", root):
        if candidate.is_dir() and any(candidate.glob("*.js")):
            return candidate
    return None


def _game_root_from_plugins_dir(plugins_dir: Path) -> Path | None:
    """Return the game root for ``<root>/www/js/plugins`` or ``<root>/js/plugins``."""
    parts = plugins_dir.parts
    if len(parts) >= 4 and parts[-3:] == ("www", "js", "plugins"):
        return plugins_dir.parents[2]
    if len(parts) >= 3 and parts[-2:] == ("js", "plugins"):
        return plugins_dir.parents[1]
    return None


def _candidate_game_roots(project_root: Path):
    """Yield plausible game roots: the project, its parents, Documents/toTranslate."""
    seen: set[Path] = set()

    def emit(path: Path):
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            return
        if resolved not in seen:
            seen.add(resolved)
            return resolved
        return None

    for path in (project_root, *project_root.parents):
        item = emit(path)
        if item is not None:
            yield item

    docs = Path.home() / "Documents" / "toTranslate"
    item = emit(docs)
    if item is not None:
        yield item
        try:
            children = sorted(docs.iterdir())
        except OSError:
            children = []
        for child in children:
            if child.is_dir():
                item = emit(child)
                if item is not None:
                    yield item


def _auto_game_path(settings: QSettings, project_root: Path) -> Path | None:
    """Prefer last used game folder, then auto-detect a game with www/js/plugins."""
    saved = str(settings.value("workflow/last_game_folder", "") or "").strip()
    if saved:
        saved_path = Path(saved).expanduser()
        if _find_plugins_dir(saved_path) is not None:
            return saved_path
    for root in _candidate_game_roots(project_root):
        if _find_plugins_dir(root) is not None:
            return root
    return None


class ScanPluginsTab(QWidget):
    """Scan plugins, pick candidates, translate selected, sync to game."""

    def __init__(self, parent=None, project_root=None):
        super().__init__(parent)
        self.project_root = Path(project_root) if project_root else _REPO_ROOT
        self.plugins_source_dir: Path | None = None
        self.game_root: Path | None = None
        self.candidates: list[dict] = []
        self.selected_names: list[str] = []
        self._worker: _TranslateWorker | None = None
        self.settings = QSettings(ORG_NAME, APP_NAME)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(Spacing.XL, Spacing.LG, Spacing.XL, Spacing.LG)
        layout.setSpacing(Spacing.LG)
        layout.addWidget(PageHeader(
            "Scan Plugins",
            "Find translatable strings in RPG Maker MV/MZ plugins. "
            "Copies go to game_plaguins_tr; nothing is written to the game until Sync.",
        ))

        row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("Path to game root or www/js/plugins")
        # Auto-fill: last used game folder, then common locations (Documents/toTranslate).
        _auto = _auto_game_path(self.settings, self.project_root)
        if _auto is not None:
            self.path_edit.setText(str(_auto))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        scan = QPushButton("Scan")
        scan.clicked.connect(self.scan)
        self.scan_button = scan
        row.addWidget(self.path_edit, 1)
        row.addWidget(browse)
        row.addWidget(scan)
        layout.addLayout(row)

        self.summary = QLabel("No scan yet.")
        layout.addWidget(self.summary)

        self.progress_label = QLabel("")
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        self.progress_label.hide()
        self.progress_bar.hide()
        layout.addWidget(self.progress_label)
        layout.addWidget(self.progress_bar)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["File / Kind", "Plugin", "Parameter", "Text"])
        self.tree.header().setSectionResizeMode(3, self.tree.header().Stretch)
        self.tree.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.tree, 1)

        actions = QHBoxLayout()
        select_all = QPushButton("Select all")
        select_all.clicked.connect(lambda: self._set_all_checked(True))
        select_none = QPushButton("Select none")
        select_none.clicked.connect(lambda: self._set_all_checked(False))
        copy_in = QPushButton("Copy selected to game_plaguins_tr/scripts")
        copy_in.clicked.connect(self.copy_selected_in)
        translate = QPushButton("Translate selected (API)")
        translate.clicked.connect(self.translate_selected)
        sync = QPushButton("Sync to game")
        sync.clicked.connect(self.sync_to_game)
        cancel = QPushButton("Cancel translation")
        cancel.setEnabled(False)
        cancel.clicked.connect(self._cancel_translation)
        self.copy_button = copy_in
        self.translate_button = translate
        self.sync_button = sync
        self.cancel_button = cancel
        for b in (select_all, select_none, copy_in, translate, sync, cancel):
            actions.addWidget(b)
        actions.addStretch(1)
        layout.addLayout(actions)

    # ---------------- scanning ----------------
    def _remember_game_path(self, root: Path) -> None:
        try:
            self.settings.setValue("workflow/last_game_folder", str(root))
        except Exception:
            pass

    def _browse(self):
        path = QFileDialog.getExistingDirectory(self, "Select game root or plugins folder")
        if path:
            self.path_edit.setText(path)
            self._remember_game_path(Path(path))

    def scan(self):
        root = Path(self.path_edit.text().strip() or ".").expanduser()
        plugins_dir = _find_plugins_dir(root)
        if plugins_dir is None:
            QMessageBox.warning(self, "Scan Plugins", "No .js plugins folder found.")
            return
        self.plugins_source_dir = plugins_dir
        self.game_root = _game_root_from_plugins_dir(plugins_dir) or root
        self._remember_game_path(root)

        try:
            import scripts.scan_plugins as scanner
            report = scanner.scan(root)
        except Exception as exc:
            QMessageBox.critical(self, "Scan Plugins", f"Scan failed:\n{exc}")
            return

        header = list(report.get("candidates", []))
        draw = list(report.get("draw_candidates", []))
        params = list(report.get("param_candidates", []))
        for c in header:
            kind = c.get("kind", "")
            c.setdefault("source", None)
            c.setdefault("quote", None)
            c.setdefault("tag", ("@" + kind) if kind and not kind.startswith("@") else kind)
            c.setdefault("origin", "header")
        for c in draw:
            c.setdefault("origin", c.get("origin") or "code")
            c.setdefault("tag", c.get("tag") or "")
            c.setdefault("source", c.get("source"))
            c.setdefault("quote", c.get("quote"))
        for c in params:
            c.setdefault("origin", "plugins")
            c.setdefault("kind", "parameter")
        self.candidates = header + draw + params

        self.tree.blockSignals(True)
        self.tree.clear()
        by_file: dict[str, list[int]] = {}
        for i, c in enumerate(self.candidates):
            by_file.setdefault(str(c.get("file", "")), []).append(i)
        for fname in sorted(by_file.keys()):
            group = QTreeWidgetItem([fname, "", "", ""])
            group.setFlags(group.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
            group.setCheckState(0, Qt.Unchecked)
            self.tree.addTopLevelItem(group)
            for idx in by_file[fname]:
                c = self.candidates[idx]
                child = QTreeWidgetItem([
                    str(c.get("kind", "")),
                    str(c.get("plugin", "")),
                    str(c.get("param", "")),
                    str(c.get("text", "")),
                ])
                child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                child.setCheckState(0, Qt.Unchecked)
                child.setData(0, Qt.UserRole, idx)
                group.addChild(child)
            group.setExpanded(True)
        self.tree.blockSignals(False)

        parts = []
        if header:
            parts.append(f"{len(header)} header")
        parts.append(f"{len(draw)} code/quest")
        parts.append(f"{len(params)} plugin parameters")
        source_note = f"Source: {plugins_dir}."
        if report.get("plugins_js"):
            source_note += f" plugins.js: {report['plugins_js']}."
        self.summary.setText(
            f"{', '.join(parts)} in {report.get('files_scanned', 0)} files. "
            f"{source_note} Copies target: {self._workspace_scripts()}"
        )

    def _on_item_changed(self, item, column):
        if column != 0:
            return
        # Keep parent tristate in sync
        pass  # Qt.ItemIsAutoTristate handles parent; we just need to not fight it

    def _set_all_checked(self, on: bool):
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(i)
            for j in range(group.childCount()):
                child = group.child(j)
                child.setCheckState(0, Qt.Checked if on else Qt.Unchecked)
        self.tree.blockSignals(False)

    def _selected_candidates(self) -> list[dict]:
        selected = []
        for i in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(i)
            for j in range(group.childCount()):
                child = group.child(j)
                if child.checkState(0) == Qt.Checked:
                    idx = child.data(0, Qt.UserRole)
                    if isinstance(idx, int) and 0 <= idx < len(self.candidates):
                        selected.append(self.candidates[idx])
        return selected

    def _workspace_scripts(self) -> Path:
        return self.project_root / "game_plaguins_tr" / "scripts"

    def _workspace_out(self) -> Path:
        return self.project_root / "game_plaguins_tr" / "translated"

    # ---------------- actions ----------------
    def copy_selected_in(self):
        import modules.pluginscan as pluginscan

        if self.plugins_source_dir is None:
            QMessageBox.warning(self, "Scan Plugins", "Scan a plugins folder first.")
            return
        names = sorted({c["file"] for c in self._selected_candidates()})
        if not names:
            QMessageBox.warning(self, "Scan Plugins", "Select candidates first.")
            return
        self._workspace_scripts().mkdir(parents=True, exist_ok=True)
        self._workspace_out().mkdir(parents=True, exist_ok=True)
        copied = pluginscan.copy_in(self.project_root, self.plugins_source_dir, names)
        self.selected_names = names
        QMessageBox.information(
            self, "Scan Plugins",
            f"Copied {len(copied)} file(s) to {self._workspace_scripts()}.",
        )

    def translate_selected(self):
        import modules.pluginscan as pluginscan

        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(self, "Scan Plugins", "Translation is already running.")
            return

        selected = self._selected_candidates()
        if not selected:
            QMessageBox.warning(self, "Scan Plugins", "Select candidates first.")
            return
        if self.plugins_source_dir is not None:
            names = sorted({c["file"] for c in selected})
            pluginscan.copy_in(self.project_root, self.plugins_source_dir, names)
            self.selected_names = names
        reply = QMessageBox.question(
            self, "Translate selected",
            f"Translate {len(selected)} selected string(s) through the API?\n"
            "Strings are sent in batches. Only copies in game_plaguins_tr are changed.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self._set_translating(True)
        self.progress_label.setText("Preparing translation…")
        self.progress_bar.setRange(0, max(1, len(selected)))
        self.progress_bar.setValue(0)

        worker = _TranslateWorker(self.project_root, selected, game_root=self.game_root)
        self._worker = worker
        worker.progress.connect(self._on_translate_progress)
        worker.done.connect(self._on_translate_done)
        worker.failed.connect(self._on_translate_failed)
        worker.cancelled.connect(self._on_translate_cancelled)
        worker.finished.connect(self._on_translate_finished)
        worker.start()

    def _set_translating(self, active: bool):
        self.translate_button.setEnabled(not active)
        self.copy_button.setEnabled(not active)
        self.sync_button.setEnabled(not active)
        self.scan_button.setEnabled(not active)
        self.cancel_button.setEnabled(active)
        self.progress_label.setVisible(active)
        self.progress_bar.setVisible(active)

    def _cancel_translation(self):
        if self._worker is not None and self._worker.isRunning():
            self._worker.requestInterruption()
            self.cancel_button.setEnabled(False)
            self.progress_label.setText("Cancelling after the current batch…")

    def _on_translate_progress(self, done: int, total: int, message: str):
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(done)
        self.progress_label.setText(message or "Translating…")

    def _on_translate_done(self, result: dict):
        box = QMessageBox(self)
        box.setWindowTitle("Scan Plugins")
        errors = result.get("errors") or []
        box.setIcon(QMessageBox.Warning if errors else QMessageBox.Information)
        box.setText(
            f"Translated {result['translated']}, skipped {result['skipped']}.\n"
            f"Tokens in/out: {result['tokens'][0]}/{result['tokens'][1]}.\n"
            f"Output in {self._workspace_out()}."
        )
        if errors:
            box.setInformativeText(f"{len(errors)} string(s)/file(s) could not be translated.")
            box.setDetailedText("\n".join(str(e) for e in errors))
        box.exec_()
        self._open_translation_page()

    def _on_translate_failed(self, message: str):
        QMessageBox.critical(self, "Scan Plugins", f"Translation failed:\n{message}")

    def _on_translate_cancelled(self):
        QMessageBox.information(
            self, "Scan Plugins",
            "Translation cancelled. Files already written in this run were kept; "
            "the current file was not written.",
        )

    def _on_translate_finished(self):
        worker = self._worker
        if worker is not None:
            worker.deleteLater()
        self._worker = None
        self.progress_bar.setValue(0)
        self._set_translating(False)

    def _open_translation_page(self):
        """Open the Translation page after translating selected candidates."""
        parent = self.parent()
        if parent is not None and hasattr(parent, "_open_manual_translation_page"):
            parent._open_manual_translation_page()

    def sync_to_game(self):
        import modules.pluginscan as pluginscan

        if self.plugins_source_dir is None:
            QMessageBox.warning(self, "Scan Plugins", "Scan a plugins folder first.")
            return
        game_plugins_dir = self.plugins_source_dir
        names = sorted({c["file"] for c in self._selected_candidates()}) or self.selected_names
        if not self._workspace_out().exists() or not any(self._workspace_out().glob("*.js")):
            QMessageBox.warning(self, "Scan Plugins", "No translated copies yet.")
            return
        reply = QMessageBox.question(
            self, "Sync to game",
            f"Replace translated plugin files in:\n{game_plugins_dir}\n\n"
            f"plugins.js (if selected) goes to:\n{game_plugins_dir.parent}\n\n"
            f"from {self._workspace_out()}?\n"
            "A .orig backup is kept next to each replaced file.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        result = pluginscan.sync_to_game(self.project_root, game_plugins_dir, names)
        QMessageBox.information(
            self, "Sync to game", f"Synced {result['synced']} file(s) to {game_plugins_dir}.",
        )
