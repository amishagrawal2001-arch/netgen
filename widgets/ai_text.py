"""Answers of Netgen AI on the screen: Markdown as formatted text, and code
exactly as it came, with Copy and Save."""
from __future__ import annotations

import html
import re
from typing import List, NamedTuple, Tuple

from PyQt5.QtCore import QUrl
from PyQt5.QtGui import QCursor, QDesktopServices, QTextCursor, QTextDocument
from PyQt5.QtWidgets import QApplication, QFileDialog, QMessageBox, QTextBrowser, QToolTip

MONO = "'SF Mono', Menlo, Consolas, 'DejaVu Sans Mono', monospace"
ENDINGS = {"python": "py", "bash": "sh", "sh": "sh", "go": "go", "yaml": "yaml", "json": "json",
           "javascript": "js", "": "txt"}
_FENCE = re.compile(r"^ {0,3}(```+|~~~+)[ \t]*([\w+#.-]*)[^\n]*\n(.*?)(?:^ {0,3}\1[ \t]*$|\Z)", re.M | re.S)


class Part(NamedTuple):
    text: str
    code: bool = False
    language: str = ""


def parts(markdown: str) -> List[Part]:
    """Text and code in turn. Code that has no end yet goes to the end."""
    found, at = [], 0
    for block in _FENCE.finditer(markdown):
        if markdown[at:block.start()].strip():
            found.append(Part(markdown[at:block.start()]))
        found.append(Part(block.group(3).rstrip("\n"), True, block.group(2).lower()))
        at = block.end()
    if markdown[at:].strip():
        found.append(Part(markdown[at:]))
    return found


def _prose(markdown: str) -> str:
    # A list right below a sentence is one for people, but not for Markdown.
    markdown = re.sub(r"(^(?![ \t]*(?:[-*+]|\d+[.)])[ \t])[^\n]*\S[^\n]*\n)(?=[ \t]*(?:[-*+]|\d+[.)])[ \t]+\S)", r"\1\n",
                      markdown, flags=re.M)
    page = QTextDocument()
    # What looks like HTML is text: "<name>" must stay readable.
    page.setMarkdown(markdown, QTextDocument.MarkdownFeatures(
        QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML))
    body = page.toHtml().partition("<body")[2].partition(">")[2].rpartition("</body>")[0]
    # The sizes of the window count, not the ones of a new document.
    return re.sub(r" font-family:'[^;]*?(?<!Mono)';| font-size:\d+pt;(?= *font-weight:(?:400|normal))", "", body)


def rendered(markdown: str, codes: List[Tuple[str, str]], buttons: bool = True) -> str:
    """HTML of an answer. Its code is added to `codes` as (language, code);
    the links Copy and Save name its place there."""
    shown = []
    for part in parts(markdown):
        if not part.code:
            shown.append(_prose(part.text))
            continue
        codes.append((part.language, part.text))
        n = len(codes) - 1
        links = (f'<a href="code:copy/{n}">Copy</a>&nbsp;&nbsp;&nbsp;<a href="code:save/{n}">Save…</a>'
                 if buttons else "")
        shown.append(
            '<table width="100%" cellpadding="8" cellspacing="0" style="margin-top:6px; margin-bottom:6px;">'
            f'<tr><td bgcolor="#e8ebf0"><span style="color:#5a6472;">{html.escape(part.language or "text")}</span></td>'
            f'<td bgcolor="#e8ebf0" align="right">{links}</td></tr>'
            f'<tr><td colspan="2" bgcolor="#f5f6f8"><pre style="font-family:{MONO}; color:#1f2933; '
            f'white-space:pre-wrap; margin:0;">{html.escape(part.text)}</pre></td></tr></table>')
    return "".join(shown)


class AnswerView(QTextBrowser):
    """Shows blocks of HTML below each other. The last one can change."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.codes: List[Tuple[str, str]] = []
        self._last = 0
        self.setOpenLinks(False)
        self.anchorClicked.connect(self._clicked)

    def empty(self) -> None:
        self.codes.clear()
        self.clear()
        self._last = 0

    def add(self, block: str) -> None:
        """Below all others. change() is about this one from now on."""
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.End)
        self._last = cursor.position()
        self._put(cursor, block)

    def change(self, block: str) -> None:
        cursor = QTextCursor(self.document())
        cursor.setPosition(self._last)
        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        self._put(cursor, block)

    def _put(self, cursor: QTextCursor, block: str) -> None:
        bar = self.verticalScrollBar()
        reads_the_end = bar.value() >= bar.maximum() - 40
        place = bar.value()
        cursor.beginEditBlock()
        cursor.removeSelectedText()
        cursor.insertHtml(block)
        cursor.endEditBlock()
        # Who scrolled up to read stays there.
        bar.setValue(bar.maximum() if reads_the_end else place)

    def to_the_end(self) -> None:
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def _clicked(self, url: QUrl) -> None:
        if url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)
            return
        what, _, n = url.path().partition("/")
        if url.scheme() != "code" or not n.isdigit() or int(n) >= len(self.codes):
            return
        language, code = self.codes[int(n)]
        if what == "copy":
            QApplication.clipboard().setText(code)
            QToolTip.showText(QCursor.pos(), "Copied", self)
        elif what == "save":
            save_code(self, code, language)


def save_code(window, code: str, language: str = "", name: str = "netgen_ai") -> str:
    """Asks where. The path, "" when it was not saved."""
    ending = ENDINGS.get(language, "txt")
    path, _ = QFileDialog.getSaveFileName(window, "Save", f"{name}.{ending}", f"*.{ending};;All files (*)")
    if not path:
        return ""
    try:
        with open(path, "w", encoding="utf-8") as file:
            file.write(code.rstrip("\n") + "\n")
    except OSError as exc:
        QMessageBox.warning(window, "Save", f"The file was not saved: {exc.strerror or exc}.")
        return ""
    return path
