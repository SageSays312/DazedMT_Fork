#!/usr/bin/env python3
"""Scan Plugins tab: find translatable strings, translate selected, sync to game."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from PyQt5.QtCore import QSettings, QThread, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar,
    QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QHeaderView,
    QTextEdit, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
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

    # Cancellation is cooperative (checked between batches in report()); let
    # app shutdown wait for the in-flight provider call to unwind instead of
    # terminate()ing a live Python thread.
    _graceful_shutdown_only = True

    progress = pyqtSignal(int, int, str)
    # Per-file status (filename, status, detail) and debug log lines, so the
    # run can be displayed in the Translation tab's run view like dialog runs.
    file_event = pyqtSignal(str, str, str)
    log_line = pyqtSignal(str)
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
                file_event=lambda name, status, detail="": self.file_event.emit(
                    str(name), str(status), str(detail)),
                log=lambda line: self.log_line.emit(str(line)),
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


class _ScanWorker(QThread):
    """Scan plugins in background to avoid freezing the UI."""
    # Read-only and time-bounded: on app shutdown the main window's generic
    # QThread sweeper should wait for the scan to finish instead of calling
    # terminate() on a live Python thread (which can abort the process).
    _graceful_shutdown_only = True
    done = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, root: Path):
        super().__init__()
        self._root = Path(root)

    def run(self):
        try:
            import scripts.scan_plugins as scanner
            report = scanner.scan(self._root)
            self.done.emit(report)
        except Exception as e:
            self.failed.emit(str(e))


class ScanPluginsTab(QWidget):
    """Scan plugins, pick candidates, translate selected, sync to game."""

    def __init__(self, parent=None, project_root=None):
        super().__init__(parent)
        self.project_root = Path(project_root) if project_root else _REPO_ROOT
        self.plugins_source_dir: Path | None = None
        self.game_root: Path | None = None
        self.candidates: list[dict] = []
        self.selected_names: list[str] = []
        self.checked: set[int] = set()
        self._by_file: dict[str, list[int]] = {}
        self._worker: _TranslateWorker | None = None
        self._scan_worker: _ScanWorker | None = None
        # Translation tab that took over the run view for the current plugin
        # run (None when the run only shows the local progress bar).
        self._plugin_run_tab = None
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

        # Translation result row — shown inline after a run, analogous to the
        # Translation tab's "Translation results" card + "Open output folder".
        result_row = QHBoxLayout()
        self.translate_result_label = QLabel("")
        self.translate_result_label.setWordWrap(True)
        self.translate_result_label.hide()
        self.open_output_button = QPushButton("📂 Open output folder")
        self.open_output_button.setVisible(False)
        self.open_output_button.clicked.connect(self.open_output_folder)
        result_row.addWidget(self.translate_result_label, 1)
        result_row.addWidget(self.open_output_button)
        layout.addLayout(result_row)

        splitter = QSplitter(Qt.Horizontal)
        # Left: tree
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0,0,0,0)
        left_label = QLabel("Files / Plugins / Params (check file to select all)")
        left_layout.addWidget(left_label)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["File", "Plugin", "Param"])
        self.tree.header().setSectionResizeMode(0, self.tree.header().ResizeToContents)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.itemSelectionChanged.connect(self._on_tree_selection_changed)
        left_layout.addWidget(self.tree)
        splitter.addWidget(left_widget)
        # Right: candidates
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0,0,0,0)
        self.cand_info_label = QLabel("Select a node on the left to see candidates.")
        right_layout.addWidget(self.cand_info_label)
        cand_btn_row = QHBoxLayout()
        self.btn_select_all_shown = QPushButton("Select all shown")
        self.btn_select_all_shown.clicked.connect(self._select_all_shown)
        self.btn_unselect_all_shown = QPushButton("Unselect all shown")
        self.btn_unselect_all_shown.clicked.connect(self._unselect_all_shown)
        cand_btn_row.addWidget(self.btn_select_all_shown)
        cand_btn_row.addWidget(self.btn_unselect_all_shown)
        cand_btn_row.addStretch(1)
        right_layout.addLayout(cand_btn_row)
        self.cand_table = QTableWidget()
        self.cand_table.setColumnCount(3)
        self.cand_table.setHorizontalHeaderLabels(["✓", "Kind/Info", "Text"])
        self.cand_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.cand_table.verticalHeader().setVisible(False)
        self.cand_table.setWordWrap(True)
        self.cand_table.itemChanged.connect(self._on_cand_table_item_changed)
        right_layout.addWidget(self.cand_table)
        splitter.addWidget(right_widget)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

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

    def refresh_from_config(self) -> None:
        """React to global config changes from the main window.

        Only fills an empty path box; never overwrites a path the user typed
        or picked. Kept cheap and side-effect-free so the main window can call
        it on every config change.
        """
        try:
            if not self.path_edit.text().strip():
                auto = _auto_game_path(self.settings, self.project_root)
                if auto is not None:
                    self.path_edit.setText(str(auto))
        except Exception:
            pass

    def scan(self):
        root = Path(self.path_edit.text().strip() or ".").expanduser()
        plugins_dir = _find_plugins_dir(root)
        if plugins_dir is None:
            QMessageBox.warning(self, "Scan Plugins", "No .js plugins folder found.")
            return
        self.plugins_source_dir = plugins_dir
        self.game_root = _game_root_from_plugins_dir(plugins_dir) or root
        self._remember_game_path(root)

        self.scan_button.setEnabled(False)
        self.summary.setText("Scanning... please wait.")
        self.progress_label.setText("Scanning plugins...")
        self.progress_label.show()
        self.progress_bar.setRange(0, 0)  # busy indicator
        self.progress_bar.show()

        worker = _ScanWorker(root)
        self._scan_worker = worker
        worker.done.connect(self._on_scan_done)
        worker.failed.connect(self._on_scan_failed)
        worker.finished.connect(self._on_scan_finished)
        worker.start()

    def _on_scan_done(self, report):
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
        self.checked = set()  # reset selection on new scan

        self.tree.blockSignals(True)
        self.tree.clear()
        self._by_file = {}
        for i, c in enumerate(self.candidates):
            self._by_file.setdefault(str(c.get("file", "")), []).append(i)
        for fname in sorted(self._by_file.keys()):
            group = QTreeWidgetItem([fname, "", ""])
            group.setFlags(group.flags() | Qt.ItemIsUserCheckable)
            idxs = self._by_file[fname]
            all_checked = all(i in self.checked for i in idxs) if idxs else False
            any_checked = any(i in self.checked for i in idxs) if idxs else False
            if all_checked:
                group.setCheckState(0, Qt.Checked)
            elif any_checked:
                group.setCheckState(0, Qt.PartiallyChecked)
            else:
                group.setCheckState(0, Qt.Unchecked)
            group.setData(0, Qt.UserRole, fname)
            self.tree.addTopLevelItem(group)
            group.setExpanded(True)
        self.tree.blockSignals(False)
        self.cand_table.setRowCount(0)
        self.cand_info_label.setText("Select a file on the left to see its candidates.")

        parts = []
        if header:
            parts.append(f"{len(header)} header")
        parts.append(f"{len(draw)} code/quest")
        parts.append(f"{len(params)} plugin parameters")
        plugins_dir = self.plugins_source_dir
        source_note = f"Source: {plugins_dir}."
        if report.get("plugins_js"):
            source_note += f" plugins.js: {report['plugins_js']}."
        self.summary.setText(
            f"{', '.join(parts)} in {report.get('files_scanned', 0)} files. "
            f"{source_note} Copies target: {self._workspace_scripts()}"
        )

    def _on_scan_failed(self, message: str):
        QMessageBox.critical(self, "Scan Plugins", f"Scan failed:\n{message}")
        self.summary.setText("Scan failed.")

    def _on_scan_finished(self):
        self.scan_button.setEnabled(True)
        self.progress_label.hide()
        self.progress_bar.setRange(0, 1)
        self.progress_bar.hide()
        worker = self._scan_worker
        if worker is not None:
            worker.deleteLater()
        self._scan_worker = None

    def _on_item_changed(self, item, column):
        if column != 0:
            return
        fname = item.data(0, Qt.UserRole)
        if not isinstance(fname, str):
            return
        idxs = self._by_file.get(fname, [])
        state = item.checkState(0)
        self.tree.blockSignals(True)
        if state == Qt.Checked:
            for i in idxs:
                self.checked.add(i)
        elif state == Qt.Unchecked:
            for i in idxs:
                self.checked.discard(i)
        # PartiallyChecked shouldn't be set by user; normalize by keeping current checked
        self.tree.blockSignals(False)
        # refresh table if this file is shown
        sel = self.tree.selectedItems()
        if sel and sel[0].data(0, Qt.UserRole) == fname:
            self._populate_cand_table_for_file(fname)

    def _on_tree_selection_changed(self):
        items = self.tree.selectedItems()
        if not items:
            self.cand_table.setRowCount(0)
            self.cand_info_label.setText("Select a file on the left to see its candidates.")
            return
        item = items[0]
        fname = item.data(0, Qt.UserRole)
        if isinstance(fname, str):
            self._populate_cand_table_for_file(fname)
        else:
            self.cand_table.setRowCount(0)
            self.cand_info_label.setText("Select a file node.")

    def _populate_cand_table_for_file(self, fname: str):
        idxs = self._by_file.get(fname, [])
        self.cand_info_label.setText(f"File: {fname}  ({len(idxs)} candidates)")
        self.cand_table.blockSignals(True)
        self.cand_table.setRowCount(0)
        for row, idx in enumerate(idxs):
            if idx < 0 or idx >= len(self.candidates):
                continue
            c = self.candidates[idx]
            self.cand_table.insertRow(row)
            # col0: checkbox
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            chk.setCheckState(Qt.Checked if idx in self.checked else Qt.Unchecked)
            chk.setData(Qt.UserRole, idx)
            self.cand_table.setItem(row, 0, chk)
            # col1: kind/info
            kind = str(c.get("kind", ""))
            plugin = str(c.get("plugin", ""))
            param = str(c.get("param", ""))
            if kind == "param_json_text":
                jp = str(c.get("json_path", ""))
                if jp:
                    param = f"{param} [{jp}]"
            info = f"{kind}\nplugin: {plugin}\nparam: {param}"
            info_item = QTableWidgetItem(info)
            info_item.setFlags(Qt.ItemIsEnabled)
            self.cand_table.setItem(row, 1, info_item)
            # col2: text
            text = str(c.get("text", ""))
            text_item = QTableWidgetItem(text)
            text_item.setFlags(Qt.ItemIsEnabled)
            self.cand_table.setItem(row, 2, text_item)
        self.cand_table.resizeRowsToContents()
        self.cand_table.blockSignals(False)

    def _on_cand_table_item_changed(self, item):
        if item.column() != 0:
            return
        idx = item.data(Qt.UserRole)
        if not isinstance(idx, int):
            return
        if item.checkState() == Qt.Checked:
            self.checked.add(idx)
        else:
            self.checked.discard(idx)
        # update corresponding group checkbox state
        # find which file contains this idx
        for fname, idxs in self._by_file.items():
            if idx in idxs:
                # update group
                for i in range(self.tree.topLevelItemCount()):
                    g = self.tree.topLevelItem(i)
                    if g.data(0, Qt.UserRole) == fname:
                        self.tree.blockSignals(True)
                        all_checked = all(j in self.checked for j in idxs) if idxs else False
                        any_checked = any(j in self.checked for j in idxs) if idxs else False
                        if all_checked:
                            g.setCheckState(0, Qt.Checked)
                        elif any_checked:
                            g.setCheckState(0, Qt.PartiallyChecked)
                        else:
                            g.setCheckState(0, Qt.Unchecked)
                        self.tree.blockSignals(False)
                        break
                break

    def _select_all_shown(self):
        for row in range(self.cand_table.rowCount()):
            chk = self.cand_table.item(row, 0)
            if chk is None:
                continue
            idx = chk.data(Qt.UserRole)
            if isinstance(idx, int):
                self.checked.add(idx)
                chk.setCheckState(Qt.Checked)
        # refresh group states for current file
        sel = self.tree.selectedItems()
        if sel:
            fname = sel[0].data(0, Qt.UserRole)
            if isinstance(fname, str):
                idxs = self._by_file.get(fname, [])
                for i in range(self.tree.topLevelItemCount()):
                    g = self.tree.topLevelItem(i)
                    if g.data(0, Qt.UserRole) == fname:
                        self.tree.blockSignals(True)
                        g.setCheckState(0, Qt.Checked)
                        self.tree.blockSignals(False)
                        break

    def _unselect_all_shown(self):
        for row in range(self.cand_table.rowCount()):
            chk = self.cand_table.item(row, 0)
            if chk is None:
                continue
            idx = chk.data(Qt.UserRole)
            if isinstance(idx, int):
                self.checked.discard(idx)
                chk.setCheckState(Qt.Unchecked)
        sel = self.tree.selectedItems()
        if sel:
            fname = sel[0].data(0, Qt.UserRole)
            if isinstance(fname, str):
                for i in range(self.tree.topLevelItemCount()):
                    g = self.tree.topLevelItem(i)
                    if g.data(0, Qt.UserRole) == fname:
                        self.tree.blockSignals(True)
                        g.setCheckState(0, Qt.Unchecked)
                        self.tree.blockSignals(False)
                        break

    def _set_all_checked(self, on: bool):
        if on:
            self.checked = set(range(len(self.candidates)))
        else:
            self.checked = set()
        # update all group states
        self.tree.blockSignals(True)
        for i in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(i)
            fname = group.data(0, Qt.UserRole)
            if not isinstance(fname, str):
                continue
            idxs = self._by_file.get(fname, [])
            all_checked = all(j in self.checked for j in idxs) if idxs else False
            any_checked = any(j in self.checked for j in idxs) if idxs else False
            if all_checked:
                group.setCheckState(0, Qt.Checked)
            elif any_checked:
                group.setCheckState(0, Qt.PartiallyChecked)
            else:
                group.setCheckState(0, Qt.Unchecked)
        self.tree.blockSignals(False)
        # refresh current table
        sel = self.tree.selectedItems()
        if sel:
            fname = sel[0].data(0, Qt.UserRole)
            if isinstance(fname, str):
                self._populate_cand_table_for_file(fname)

    def _selected_candidates(self) -> list[dict]:
        return [self.candidates[i] for i in sorted(self.checked) if 0 <= i < len(self.candidates)]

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
        has_json = any(c.get("kind") == "param_json_text" for c in selected)
        if has_json:
            QMessageBox.information(
                self, "Scan Plugins",
                "Selected JSON-in-string parameter entries (param_json_text).\n"
                "Automatic write-back is supported (experimental): the JSON parameter literal "
                "will be rebuilt. Always review the result and keep backups (.orig)."
            )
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

        self.translate_result_label.hide()
        self.open_output_button.setVisible(False)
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

        # Show the run in the Translation tab's execution view (file table with
        # statuses/progress + translation log), exactly like the dialog-
        # translation flow. If the Translation tab cannot take the run over
        # (a dialog run is active), fall back to the local progress bar here
        # and jump to the Translation page when the run finishes.
        self._plugin_run_tab = None
        tt = self._translation_tab()
        if tt is not None and hasattr(tt, "begin_plugin_translation_run"):
            names = sorted({str(c.get("file")) for c in selected if c.get("file")})
            try:
                if tt.begin_plugin_translation_run(names):
                    self._plugin_run_tab = tt
                    tt._plugin_run_stop = worker.requestInterruption
                    worker.file_event.connect(self._on_plugin_file_event)
                    worker.log_line.connect(self._on_plugin_log_line)
            except Exception:
                self._plugin_run_tab = None
        if self._plugin_run_tab is not None:
            self._open_translation_page()
        worker.start()

    def _translation_tab(self):
        """The main window's Translation tab, when this tab is embedded."""
        try:
            return getattr(self.window(), "translation_tab", None)
        except Exception:
            return None

    def _on_plugin_file_event(self, filename, status, detail):
        tt = self._plugin_run_tab
        if tt is None:
            return
        try:
            tt.update_plugin_file_row(filename, status, detail)
        except Exception:
            pass

    def _on_plugin_log_line(self, line):
        tt = self._plugin_run_tab
        if tt is None:
            return
        try:
            tt.append_plugin_log(line)
        except Exception:
            pass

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
        # Show the result inline on this tab (like the Translation tab's results
        # card) and finalize the run view when the Translation tab took the run
        # over; otherwise jump there now (same scheme as dialog translation).
        errors = result.get("errors") or []
        text = (
            f"Translated {result['translated']}, skipped {result['skipped']}. "
            f"Tokens in/out: {result['tokens'][0]}/{result['tokens'][1]}. "
            f"Output: {self._workspace_out()}."
        )
        if errors:
            text += f" {len(errors)} string(s)/file(s) could not be translated (hover for details)."
        self.translate_result_label.setText(text)
        self.translate_result_label.setToolTip("\n".join(str(e) for e in errors))
        self.translate_result_label.show()
        self.open_output_button.setVisible(True)
        tt = self._plugin_run_tab
        if tt is not None:
            try:
                tt.finish_plugin_translation_run(result)
            except Exception:
                pass
        else:
            self._open_translation_page()

    def _open_translation_page(self):
        """Jump to the Translation page — same scheme as the dialog-translation
        flow (workflow_tab): switch_page(PAGE_TRANSLATION), falling back to the
        content stack index plus nav-button state sync."""
        win = self.window()
        try:
            if hasattr(win, "switch_page"):
                page = getattr(win, "PAGE_TRANSLATION", 4)
                win.switch_page(page)
            elif hasattr(win, "content_stack"):
                win.content_stack.setCurrentIndex(4)
                if hasattr(win, "nav_buttons"):
                    for i, btn in enumerate(win.nav_buttons):
                        btn.setChecked(i == 4)
        except Exception:
            pass

    def _on_translate_failed(self, message: str):
        tt = self._plugin_run_tab
        if tt is not None:
            try:
                tt.finish_plugin_translation_run(error=message)
            except Exception:
                pass
        QMessageBox.critical(self, "Scan Plugins", f"Translation failed:\n{message}")

    def _on_translate_cancelled(self):
        tt = self._plugin_run_tab
        if tt is not None:
            try:
                tt.finish_plugin_translation_run(
                    error="Translation cancelled", cancelled=True)
            except Exception:
                pass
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

    def open_output_folder(self):
        """Open the translated-plugin output folder (like the Translation tab)."""
        self.open_folder(self._workspace_out())

    def open_folder(self, folder_path):
        """Open a folder in the system file explorer."""
        try:
            import platform
            import subprocess
            if platform.system() == "Windows":
                subprocess.run(["explorer", str(folder_path)])
            elif platform.system() == "Darwin":  # macOS
                subprocess.run(["open", str(folder_path)])
            else:  # Linux
                subprocess.run(["xdg-open", str(folder_path)])
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to open folder:\n{str(e)}")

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