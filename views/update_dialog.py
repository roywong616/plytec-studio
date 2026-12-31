# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Marco Sumari Tellez and IngeTrazo contributors.
"""Help ▸ Check for Updates…, and the same look once a day at start.

The look at start never interrupts: it runs off the GUI thread, says nothing
when up to date or offline, and its window neither blocks the model nor takes
the keyboard from a tool in use.
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, QSettings, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
)

from core import update_check
from core.i18n import tr
from core.version import __version__

#: While a modal question is up (units at start, a save prompt), wait.
_RETRY_MS = 5000


class UpdateDialog(QDialog):
    """A newer version: its notes, and what to do about it."""

    def __init__(self, release, parent=None, current: str = __version__):
        super().__init__(parent)
        self.release = release
        self.setWindowTitle(tr("Updates"))
        self.setModal(False)
        self.resize(560, 460)
        col = QVBoxLayout(self)

        title = QLabel(tr("PLYTEC Studio {version} is available",
                          version=release.version))
        font = title.font()
        font.setPointSizeF(font.pointSizeF() * 1.3)
        font.setBold(True)
        title.setFont(font)
        col.addWidget(title)
        col.addWidget(QLabel(tr("You have version {current}. Published on {date}.",
                                current=current, date=release.date)))

        col.addWidget(QLabel(tr("What's new:")))
        self.notes = QTextBrowser()
        self.notes.setOpenExternalLinks(True)
        self.notes.setMarkdown(release.notes)
        col.addWidget(self.notes, 1)

        self.progress = None
        row = QHBoxLayout()
        self.skip_button = QPushButton(tr("Skip This Version"))
        self.skip_button.clicked.connect(self._skip)
        row.addWidget(self.skip_button)
        row.addStretch(1)
        self.later_button = QPushButton(tr("Remind Me Later"))
        self.later_button.clicked.connect(self.reject)
        row.addWidget(self.later_button)
        btn_label = tr("Update && Restart Now") if getattr(release, "asset_url", "") and getattr(__import__("sys"), "frozen", False) else tr("Download")
        self.download_button = QPushButton(btn_label)
        self.download_button.setDefault(True)
        self.download_button.clicked.connect(self._download)
        row.addWidget(self.download_button)
        col.addLayout(row)

    def _skip(self) -> None:
        update_check.skip_version(QSettings(), self.release.version)
        self.reject()

    def _download(self) -> None:
        import sys
        if getattr(self.release, "asset_url", "") and getattr(sys, "frozen", False):
            self._start_direct_update()
            return
        from core.desktop_open import open_url
        open_url(self.release.url)
        self.accept()

    def _start_direct_update(self) -> None:
        from PySide6.QtWidgets import QProgressBar
        if self.progress is None:
            self.progress = QProgressBar(self)
            self.progress.setRange(0, 100)
            self.layout().insertWidget(self.layout().count() - 1, self.progress)
        self.download_button.setEnabled(False)
        self.skip_button.setEnabled(False)
        self.later_button.setEnabled(False)
        self.download_button.setText(tr("Updating…"))

        def worker():
            import os
            import shutil
            import subprocess
            import sys
            import tempfile
            import urllib.request
            import zipfile
            from pathlib import Path
            from core.tls import https_context

            try:
                tmp_dir = Path(tempfile.mkdtemp(prefix="plytec_upd_"))
                dest = tmp_dir / self.release.asset_name
                req = urllib.request.Request(self.release.asset_url, headers={"User-Agent": update_check.USER_AGENT})
                with urllib.request.urlopen(req, timeout=60, context=https_context()) as resp:
                    total = int(resp.headers.get("Content-Length") or 0)
                    done = 0
                    with dest.open("wb") as f:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            f.write(chunk)
                            done += len(chunk)
                            if total > 0:
                                pct = min(99, int(done * 100 / total))
                                QTimer.singleShot(0, lambda p=pct: self.progress.setValue(p))

                QTimer.singleShot(0, lambda: self.progress.setValue(100))

                if sys.platform == "darwin":
                    # Mount DMG, copy PLYTEC Studio.app over current .app, detach, relaunch
                    mnt = tmp_dir / "mnt"
                    mnt.mkdir(exist_ok=True)
                    subprocess.run(["hdiutil", "attach", str(dest), "-mountpoint", str(mnt), "-nobrowse", "-quiet"], check=True)
                    src_app = mnt / "PLYTEC Studio.app"
                    # sys.executable -> .../PLYTEC Studio.app/Contents/MacOS/PLYTEC Studio
                    cur_app = Path(sys.executable).resolve().parents[2]
                    if not str(cur_app).endswith(".app"):
                        cur_app = Path("/Applications/PLYTEC Studio.app")
                    script = (
                        f"sleep 1\n"
                        f"rm -rf '{cur_app}'\n"
                        f"ditto '{src_app}' '{cur_app}'\n"
                        f"hdiutil detach '{mnt}' -quiet || true\n"
                        f"open -n '{cur_app}'\n"
                    )
                    sh = tmp_dir / "apply.sh"
                    sh.write_text(script, encoding="utf-8")
                    subprocess.Popen(["/bin/bash", str(sh)], start_new_session=True)
                    QTimer.singleShot(0, QApplication.quit)
                elif sys.platform == "win32":
                    ext_dir = tmp_dir / "ext"
                    with zipfile.ZipFile(dest, "r") as zf:
                        zf.extractall(ext_dir)
                    app_dir = Path(sys.executable).resolve().parent
                    pid = os.getpid()
                    bat = tmp_dir / "apply.bat"
                    bat.write_text(
                        f"@echo off\r\n"
                        f":wait\r\n"
                        f"tasklist /FI \"PID eq {pid}\" 2>NUL | find /I \"{pid}\" >NUL\r\n"
                        f"if not errorlevel 1 (timeout /t 1 /nobreak >NUL & goto wait)\r\n"
                        f"xcopy /E /Y /I \"{ext_dir}\\*\" \"{app_dir}\\\" >NUL\r\n"
                        f"start \"\" \"{app_dir}\\PLYTEC Studio.exe\"\r\n",
                        encoding="utf-8",
                    )
                    subprocess.Popen(["cmd", "/c", str(bat)], creationflags=0x08000000, start_new_session=True)
                    QTimer.singleShot(0, QApplication.quit)
            except Exception as exc:
                QTimer.singleShot(0, lambda m=str(exc): (
                    QMessageBox.warning(self, tr("Update Failed"), m),
                    self.download_button.setEnabled(True),
                    self.skip_button.setEnabled(True),
                    self.later_button.setEnabled(True),
                    self.download_button.setText(tr("Retry Update")),
                ))

        threading.Thread(target=worker, daemon=True).start()


class _Check(QObject):
    """Carries the answer from the worker thread back to the GUI thread."""

    answered = Signal(object, str)

    def __init__(self, window, quiet: bool, current: str):
        super().__init__(window)
        self.window = window
        self.quiet = quiet
        self.current = current
        # A bound method of this QObject, so Qt queues it onto the GUI thread.
        self.answered.connect(self._on_answer, Qt.QueuedConnection)

    def run(self, fetch) -> None:
        def work():
            try:
                result, error = fetch(), ""
            except update_check.UpdateCheckError as exc:
                result, error = None, str(exc) or "error"
            try:
                self.answered.emit(result, error)
            except RuntimeError:  # the window closed meanwhile
                pass
        threading.Thread(target=work, daemon=True).start()

    @Slot(object, str)
    def _on_answer(self, release, error: str) -> None:
        self.deleteLater()
        settings = QSettings()
        if error:
            if not self.quiet:
                QMessageBox.warning(self.window, tr("Updates"), tr(
                    "Could not check for updates. Check your internet "
                    "connection and try again."))
            return
        update_check.mark_checked(settings)
        if not update_check.is_newer(release.version, self.current):
            if not self.quiet:
                QMessageBox.information(self.window, tr("Updates"), tr(
                    "You have the latest version ({version}).",
                    version=self.current))
            return
        if self.quiet and update_check.is_skipped(settings, release.version):
            return
        show_release(self.window, release, self.quiet, self.current)


def show_release(window, release, quiet: bool, current: str = __version__) -> None:
    if quiet and QApplication.activeModalWidget() is not None:
        QTimer.singleShot(_RETRY_MS, window, lambda: show_release(
            window, release, quiet, current))
        return
    old = getattr(window, "_update_dialog", None)
    if old is not None:
        old.close()
        old.deleteLater()
    dialog = UpdateDialog(release, window, current)
    if quiet:
        dialog.setAttribute(Qt.WA_ShowWithoutActivating)
    window._update_dialog = dialog
    dialog.show()


def start_check(window, quiet: bool, fetch=None, current: str = __version__) -> None:
    """``quiet``: the look at start, subject to Preferences and once a day."""
    if quiet and not update_check.should_check_at_start(QSettings()):
        return
    _Check(window, quiet, current).run(fetch or update_check.fetch_latest)
