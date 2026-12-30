"""
Text card composer (cloze, or a front and a back) — a panel docked to the right of the slide, and the column of
cards it has already made docked to the left.

Not every slide wants occlusion. Text-heavy ones are better as a cloze card
with the slide kept underneath as the extra, and that is what this is for:
Ctrl+Shift+V opens the panel, you type the fact, wrap the bit to test, and
Ctrl+Return files it.

While the panel is open the slide's own words can be selected: slide them
into the panel, or use the buttons beside the selection. Blanking a few words
brings the whole line they are in (slide_text.py).

The panel takes the top half of the window's height and no more, so the
Add button never crowds Create All Cards below it. Both halves live inside
the occlusion window rather than floating over it:
a separate window covers the very slide you are reading from, and has to be
moved out of the way by hand every time. On creation the card flies across
to the left column and stays there, truncated, as a record of what this
slide has already produced — per slide, and saved with the session.

Notes are plain Cloze notes, written by Create All Cards along with the
occlusion ones (see card_builder.create_cloze_notes) — nothing here touches
the collection — so they survive this add-on being removed.
"""
import re
import uuid
from typing import Optional

from aqt.qt import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QCheckBox,
    QPlainTextEdit, QLineEdit, QFrame, QPropertyAnimation, QEasingCurve,
    QPoint, QRect, Qt, QShortcut, QKeySequence, QTextCursor, QTimer,
    QScrollArea, QEvent, QGraphicsOpacityEffect, QSizePolicy, QMenu,
    QApplication, QToolButton, QButtonGroup, QPainter, QPointF, pyqtSignal,
)
from . import card_builder, slide_text


_PURPLE = "#6e5aa8"
PANEL_W = 306          # composer, right of the slide
COLUMN_W = 178         # made-cards column, left of the slide
_CHIP_CHARS = 78       # how much of a card's text a chip keeps

_QSS = f"""
#clozeTitle {{ font-size: 14px; font-weight: bold; }}
#clozeSlide, #clozeHint {{
    color: rgba(127,127,127,0.95); font-size: 11px;
}}
#clozeStatus {{ font-size: 11px; font-weight: bold; }}
QPlainTextEdit {{
    border: 1px solid rgba(127,127,127,0.30);
    border-radius: 8px; padding: 8px; font-size: 13px;
    background: rgba(127,127,127,0.06);
}}
QPlainTextEdit:focus {{ border: 1px solid {_PURPLE}; }}
QPlainTextEdit[ready="true"] {{ border: 1px dashed {_PURPLE}; }}
QPlainTextEdit[drop="true"] {{
    border: 1px solid {_PURPLE}; background: rgba(131,110,170,0.18);
}}
QLineEdit {{
    border: 1px solid rgba(127,127,127,0.30);
    border-radius: 8px; padding: 5px 8px; background: transparent;
}}
QLineEdit:focus {{ border: 1px solid {_PURPLE}; }}
QCheckBox {{ font-size: 12px; }}
QPushButton#clozeAdd {{
    background: {_PURPLE}; color: white; font-weight: bold;
    padding: 6px 16px; border-radius: 7px; border: none;
}}
QPushButton#clozeAdd:hover {{ background: #75619b; }}
QPushButton#clozeAdd:pressed {{ background: #67548c; }}
QPushButton#clozeSlideText {{
    background: transparent; border: none; padding: 0 2px;
    color: {_PURPLE}; font-size: 11px; font-weight: bold;
}}
QPushButton#clozeSlideText:hover {{ color: #9b86c4; }}
QPushButton#clozeSlideText:pressed {{ color: #67548c; }}
"""

# the slid text under the pointer
_GHOST_QSS = f"""
QLabel {{ background: {_PURPLE}; color: white; font-size: 12px;
          padding: 4px 8px; border-radius: 6px; }}
"""

_CHIP_QSS = f"""
QFrame#clozeCard {{
    background: rgba(131,110,170,0.11);
    border: 1px solid rgba(127,127,127,0.20);
    border-left: 3px solid {_PURPLE};
    border-radius: 7px;
}}
QLabel {{ font-size: 11px; }}
QLabel#chipCount {{ color: rgba(127,127,127,0.85); font-size: 10px; }}
"""


def _native(keys: str) -> str:
    return QKeySequence(keys).toString(QKeySequence.SequenceFormat.NativeText)


def _plain(text: str) -> str:
    """A cloze's text as it reads, for the chip: markers out, spacing tidied."""
    out = re.sub(r"\{\{c\d+::(.*?)(?:::[^}]*)?\}\}", r"\1", text or "",
                 flags=re.DOTALL)
    return re.sub(r"\s+", " ", out).strip()


# ------------------------------------------------------------------- column

class ClozeChip(QFrame):
    """One made card, truncated. The full text is on the tooltip.

    Click to load it back into the composer, right-click for the rest.
    `entry` is the stored card record, or None for the throwaway copy that
    does the flying.
    """

    activated = pyqtSignal(object)
    delete_requested = pyqtSignal(object)

    def __init__(self, text: str, parent=None, entry: Optional[dict] = None,
                 count: int = 0):
        super().__init__(parent)
        self.entry = entry
        self.setObjectName("clozeCard")
        self.setStyleSheet(_CHIP_QSS)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        full = _plain(text)
        short = full if len(full) <= _CHIP_CHARS else full[:_CHIP_CHARS - 1] + "…"
        label = QLabel(short)
        label.setWordWrap(True)
        # A wrapped QLabel only knows its height once it knows its width, and
        # a QVBoxLayout asked to size one ends up handing out the leftover
        # space between the chips instead of below them. The column is a
        # fixed width, so settle both here and let the chip be Fixed-height:
        # then the layout has nothing to guess at and the stretch gets it all.
        inner = COLUMN_W - 22
        label.setFixedWidth(inner)
        label.setFixedHeight(label.heightForWidth(inner))
        lay.addWidget(label)

        n = card_builder.text_card_count(entry) if entry else count
        count = QLabel(f"{n} card{'s' if n != 1 else ''}")
        count.setObjectName("chipCount")
        count.setAlignment(Qt.AlignmentFlag.AlignRight)
        lay.addWidget(count)

        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Fixed)
        self._full = full
        self.setToolTip(full)
        if entry is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        if (self.entry is not None
                and event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.pos())):
            self.activated.emit(self.entry)
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        if self.entry is None:
            return
        menu = QMenu(self)
        menu.addAction("Edit", lambda: self.activated.emit(self.entry))
        menu.addAction(
            "Copy Text",
            lambda: QApplication.clipboard().setText(self.entry["text"]))
        menu.addSeparator()
        menu.addAction("Delete Card",
                       lambda: self.delete_requested.emit(self.entry))
        menu.exec(event.globalPos())


class ClozeColumn(QWidget):
    """The cards made from the slide on screen, newest last."""

    card_activated = pyqtSignal(object)
    card_delete_requested = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(COLUMN_W)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        self._count = QLabel("")
        self._count.setObjectName("clozeHint")
        self._count.setStyleSheet("color:rgba(127,127,127,0.95);font-size:11px;")
        outer.addWidget(self._count)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        inner = QWidget()
        self._list = QVBoxLayout(inner)
        self._list.setContentsMargins(0, 0, 0, 0)
        self._list.setSpacing(6)
        self._list.addStretch()
        self._scroll.setWidget(inner)
        outer.addWidget(self._scroll, stretch=1)

    def set_cards(self, cards: list):
        """Show the cards for one slide (replacing whatever was shown)."""
        while self._list.count() > 1:
            item = self._list.takeAt(0)
            w = item.widget()
            if w is not None:
                # unparent now rather than only scheduling the delete: this
                # runs inside a modal dialog's event loop, where a widget
                # waiting on deleteLater would keep painting over the column
                w.setParent(None)
                w.deleteLater()
        for card in cards:
            self._list.insertWidget(self._list.count() - 1, self._chip(card))
        n = len(cards)
        self._count.setText(f"{n} text card{'s' if n != 1 else ''}")
        self.setVisible(n > 0)

    def _chip(self, card: dict) -> ClozeChip:
        chip = ClozeChip(card["text"], entry=card)
        chip.activated.connect(self.card_activated)
        chip.delete_requested.connect(self.card_delete_requested)
        return chip

    def add_card(self, card: dict) -> ClozeChip:
        """Append one card and hand back its chip (hidden, for the fly-in)."""
        chip = self._chip(card)
        effect = QGraphicsOpacityEffect(chip)
        effect.setOpacity(0.0)
        chip.setGraphicsEffect(effect)
        self._list.insertWidget(self._list.count() - 1, chip)
        n = self._list.count() - 1
        self._count.setText(f"{n} text card{'s' if n != 1 else ''}")
        self.setVisible(True)
        return chip

    def scroll_to_end(self):
        bar = self._scroll.verticalScrollBar()
        bar.setValue(bar.maximum())


# ----------------------------------------------------------------- composer

class _Grip(QLabel):
    """The handle that says the selection can be dragged, and drags it."""

    def __init__(self, canvas):
        super().__init__("Drag")
        self._canvas = canvas
        self._from: Optional[QPoint] = None
        self.dragging = False
        self.setCursor(Qt.CursorShape.OpenHandCursor)

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self.palette().color(self.foregroundRole()))
        for col in (0, 1):
            for row in (-1, 0, 1):
                p.drawEllipse(QPointF(10 + col * 4.5, self.height() / 2 + row * 4.5),
                              1.3, 1.3)
        p.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._from = event.globalPosition().toPoint()

    def mouseMoveEvent(self, event):
        if self._from is None:
            return
        pos = event.globalPosition().toPoint()
        if not self.dragging and (pos - self._from).manhattanLength() < 4:
            return
        self.dragging = True
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self._canvas.words_sliding.emit(pos)

    def mouseReleaseEvent(self, event):
        was, self.dragging, self._from = self.dragging, False, None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        if was:
            self._canvas.words_dropped.emit(event.globalPosition().toPoint())


class WordBar(QFrame):
    """The buttons beside a selection on the slide: what to make of it."""

    picked = pyqtSignal(str)

    def __init__(self, canvas):
        super().__init__(canvas)
        self.setObjectName("wordBar")
        self.setCursor(Qt.CursorShape.ArrowCursor)
        row = QHBoxLayout(self)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(2)
        self.grip = _Grip(canvas)
        row.addWidget(self.grip)
        self.btns = {}
        for key, label in (("cloze", "Cloze"), ("front", "Front"), ("back", "Back")):
            b = QToolButton()
            b.setText(label)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(lambda _=False, k=key: self.picked.emit(k))
            row.addWidget(b)
            self.btns[key] = b
        self.hide()

    def show_by(self, rect: QRect, keys: tuple, colors: dict):
        """Under the selection, or over it when there is no room."""
        self.setStyleSheet(
            f"QFrame#wordBar {{ background:{colors['window']};"
            f" border:1px solid {colors['line']}; border-radius:8px; }}"
            f"QLabel {{ border-radius:6px; padding:5px 9px 5px 21px; font-size:12px;"
            f" font-weight:600; color:white; background:{_PURPLE}; }}"
            f"QToolButton {{ border:none; border-radius:6px; padding:5px 10px;"
            f" font-size:12px; color:{colors['text']}; background:transparent; }}"
            f"QToolButton:hover {{ background:{colors['hover']}; }}")
        for key, b in self.btns.items():
            b.setVisible(key in keys)
        self.adjustSize()
        area = self.parentWidget().rect()
        y = rect.bottom() + 6
        if y + self.height() > area.height():
            y = max(0, rect.top() - 6 - self.height())
        x = rect.center().x() - self.width() // 2
        self.move(max(0, min(x, area.width() - self.width())), y)
        self.show()
        self.raise_()


class ClozeComposer(QWidget):
    """Right-hand panel; `owner` is the PDFOcclusionDialog it reads slides from."""

    card_created = pyqtSignal(dict)
    card_updated = pyqtSignal(dict)

    def __init__(self, owner):
        super().__init__(owner)
        self._owner = owner
        self._added = 0
        self._editing: Optional[dict] = None
        self._kind = "cloze"             # or "basic": a front and a back
        self._ghost: Optional[QLabel] = None
        self.setFixedWidth(PANEL_W)
        self.setStyleSheet(_QSS)
        self._build_ui()

    # ------------------------------------------------------------------ ui

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 0, 0, 0)
        root.setSpacing(8)

        head = QHBoxLayout()
        self._title = QLabel("Editing Card")
        self._title.setObjectName("clozeTitle")
        self._title.setVisible(False)
        self._kinds = QFrame()
        self._kinds.setObjectName("seg")
        self._kinds.setFixedHeight(30)
        seg = QHBoxLayout(self._kinds)
        seg.setContentsMargins(3, 3, 3, 3)
        seg.setSpacing(2)
        group = QButtonGroup(self)
        self._kind_btns = {}
        for kind, label in (("cloze", "Cloze"), ("basic", "Front and Back")):
            b = QToolButton()
            b.setObjectName("segBtn")
            b.setText(label)
            b.setCheckable(True)
            b.setFixedHeight(24)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setStyleSheet("font-size:12px; padding:0 4px;")
            b.clicked.connect(lambda _=False, k=kind: self._pick_kind(k))
            group.addButton(b)
            seg.addWidget(b)
            self._kind_btns[kind] = b
        head.addWidget(self._kinds, stretch=1)
        self._slide_label = QLabel("")
        self._slide_label.setObjectName("clozeSlide")
        head.addWidget(self._title)
        head.addStretch()
        head.addWidget(self._slide_label)
        root.addLayout(head)

        self._text = QPlainTextEdit()
        self._text.setMinimumHeight(120)
        self._text.setPlaceholderText("Drag Words Here From the Slide")
        root.addWidget(self._text, stretch=1)
        self._front, self._back = QPlainTextEdit(), QPlainTextEdit()
        for field, name in ((self._front, "Front"), (self._back, "Back")):
            field.setPlaceholderText(name)
            field.setMinimumHeight(56)
            field.setTabChangesFocus(True)
            root.addWidget(field, stretch=1)

        # the one shortcut nobody finds on their own: how to make the cloze
        self._hint = hint = QLabel(f"Select text, then <b>{_native('Ctrl+Shift+C')}</b>")
        hint.setObjectName("clozeHint")
        hint.setTextFormat(Qt.TextFormat.RichText)
        # The button sits on the hint's line rather than getting a row of its
        # own: it belongs to the editor above, and the panel has no height to
        # spare before the Add button starts crowding Create All Cards.
        self._slide_text_btn = QPushButton("Add All Text")
        self._slide_text_btn.setObjectName("clozeSlideText")
        self._slide_text_btn.setAutoDefault(False)
        self._slide_text_btn.setDefault(False)
        self._slide_text_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._slide_text_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._slide_text_btn.setToolTip("Paste this slide's text")
        self._slide_text_btn.clicked.connect(self._pull_slide_text)
        hint_row = QHBoxLayout()
        hint_row.setContentsMargins(0, 0, 0, 0)
        hint_row.addWidget(hint)
        hint_row.addStretch()
        hint_row.addWidget(self._slide_text_btn)
        root.addLayout(hint_row)

        self._extra = QLineEdit()
        self._extra.setPlaceholderText("Extra")
        self._extra.installEventFilter(self)   # Return adds, never "Create All"
        root.addWidget(self._extra)

        self._slide_check = QCheckBox("Add Slide as Extra")
        self._slide_check.setChecked(True)
        self._slide_check.setToolTip("Slide goes under the answer")
        root.addWidget(self._slide_check)

        foot = QHBoxLayout()
        self._status = QLabel("")
        self._status.setObjectName("clozeStatus")
        self._status.setWordWrap(True)
        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setAutoDefault(False)
        self._cancel_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._cancel_btn.setVisible(False)
        self._cancel_btn.clicked.connect(self.reset_editing)
        self._add_btn = QPushButton(f"Add Card  {_native('Ctrl+Return')}")
        self._add_btn.setObjectName("clozeAdd")
        self._add_btn.setAutoDefault(False)
        self._add_btn.setDefault(False)
        self._add_btn.clicked.connect(self._add)
        foot.addWidget(self._status, stretch=1)
        foot.addWidget(self._cancel_btn)
        foot.addWidget(self._add_btn)
        root.addLayout(foot)
        self._set_kind("cloze")

        # Scoped to the panel: they must not fire while the canvas has focus,
        # and Ctrl+Return especially must never reach the dialog's default
        # button (which is Create All Cards).
        for keys, fn in (("Ctrl+Return", self._add),
                         ("Ctrl+Enter", self._add),
                         ("Ctrl+Shift+C", self._cloze_key),
                         ("Ctrl+Alt+Shift+C", lambda: self._wrap_cloze(True))):
            sc = QShortcut(QKeySequence(keys), self, fn)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)

    def eventFilter(self, obj, event):
        if (obj is self._extra and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)):
            self._add()
            return True
        return super().eventFilter(obj, event)

    def focus_editor(self):
        self._fields()[0].setFocus()

    def _fields(self) -> tuple:
        return (self._text,) if self._kind == "cloze" else (self._front, self._back)

    def _pick_kind(self, kind: str):
        self._set_kind(kind)
        self.focus_editor()

    def _set_kind(self, kind: str):
        """Cloze, or a front and a back. Each keeps what is typed in it."""
        self._kind = kind
        self._kind_btns[kind].setChecked(True)
        cloze = kind == "cloze"
        for w in (self._text, self._hint, self._slide_text_btn, self._extra):
            w.setVisible(cloze)
        for w in (self._front, self._back):
            w.setVisible(not cloze)
        self._slide_check.setText("Add Slide as Extra" if cloze
                                  else "Add Slide to Back")

    # ----------------------------------------------------- slide selection

    def actions(self) -> tuple:
        """What a selection on the slide can become. A card being rewritten
        stays the kind it is: its note already has a type."""
        if self._editing:
            return ("cloze",) if self._kind == "cloze" else ("front", "back")
        return ("cloze", "front", "back")

    def take(self, action: str):
        """Put the words selected on the slide on the card."""
        canvas = self._owner.slide_canvas()
        lines, sel = canvas.word_selection()
        if not sel or action not in self.actions():
            return
        self._set_kind("cloze" if action == "cloze" else "basic")
        if action == "cloze":
            field = self._text
            existing = field.toPlainText()
            new, what = slide_text.cloze_into(
                existing, *slide_text.sentence(lines, sel),
                card_builder.next_cloze_number(existing))
            if what == "hidden":
                self._say("Already hidden", ok=False)
            elif what == "text":
                self._say("Now select what to hide")
        else:
            field = self._front if action == "front" else self._back
            new = slide_text.append(field.toPlainText(),
                                    slide_text.selected_text(lines, sel))
        canvas.clear_words()
        if new != field.toPlainText():
            cur = field.textCursor()        # through the cursor, so Ctrl+Z undoes it
            cur.select(QTextCursor.SelectionType.Document)
            cur.insertText(new)
        field.setFocus()

    def _target(self, pos: QPoint) -> Optional[str]:
        """Where text slid to `pos` (global) would go."""
        p = self.mapFromGlobal(pos)
        if not self.isVisible() or not self.rect().contains(p):
            return None
        if self._kind == "cloze":
            return "cloze"
        return "front" if p.y() < self._back.y() else "back"

    def _mark_target(self, target: Optional[str]):
        for key, field in (("cloze", self._text), ("front", self._front),
                           ("back", self._back)):
            if bool(field.property("drop")) != (key == target):
                field.setProperty("drop", key == target)
                field.style().unpolish(field)
                field.style().polish(field)

    def show_ready(self, on: bool):
        """Mark the boxes that would take the words selected on the slide."""
        for field in (self._text, self._front, self._back):
            if bool(field.property("ready")) != on:
                field.setProperty("ready", on)
                field.style().unpolish(field)
                field.style().polish(field)

    def sliding(self, pos: QPoint):
        """The selection is on its way: show it under the pointer."""
        if self._ghost is None:
            text = " ".join(slide_text.selected_text(
                *self._owner.slide_canvas().word_selection()).split())
            self._ghost = QLabel(text if len(text) <= 40 else text[:39] + "…",
                                 self.window())
            self._ghost.setStyleSheet(_GHOST_QSS)
            self._ghost.setAttribute(
                Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self._ghost.adjustSize()
            self._ghost.show()
            self._ghost.raise_()
        self._ghost.move(self.window().mapFromGlobal(pos) + QPoint(10, 10))
        self._mark_target(self._target(pos))

    def dropped(self, pos: QPoint):
        if self._ghost is not None:
            self._ghost.setParent(None)
            self._ghost.deleteLater()
            self._ghost = None
        self._mark_target(None)
        target = self._target(pos)
        if target:
            self.take(target)

    def _cloze_key(self):
        """Ctrl+Shift+C: what is selected in the text, else on the slide."""
        if self._kind == "cloze" and self._text.textCursor().hasSelection():
            self._wrap_cloze(False)
        elif self._owner.slide_canvas().word_selection()[1]:
            self.take("cloze")
        elif self._kind == "cloze":
            self._wrap_cloze(False)

    # ------------------------------------------------------------- editing

    def editing_uid(self) -> Optional[str]:
        """Which stored card is in the panel, if any. Records are keyed by
        their own uid, not a note id — they may not have a note yet."""
        return self._editing.get("uid") if self._editing else None

    def load_card(self, entry: dict):
        """Put an already-made card back in the panel to be rewritten."""
        self._editing = dict(entry)
        self._set_kind("basic" if "back" in entry else "cloze")
        self._fields()[0].setPlainText(entry.get("text", ""))
        self._back.setPlainText(entry.get("back", ""))
        self._extra.setText(entry.get("extra", ""))
        self._slide_check.setChecked(bool(entry.get("slide", True)))
        self._title.setVisible(True)
        self._kinds.setVisible(False)
        self._add_btn.setText(f"Save  {_native('Ctrl+Return')}")
        self._cancel_btn.setVisible(True)
        self.refresh_slide()
        self.focus_editor()
        self._fields()[0].moveCursor(QTextCursor.MoveOperation.End)

    def reset_editing(self):
        """Back to composing a new card."""
        self._editing = None
        for field in self._fields():
            field.clear()
        self._extra.clear()
        self._slide_check.setChecked(True)
        self._title.setVisible(False)
        self._kinds.setVisible(True)
        self._add_btn.setText(f"Add Card  {_native('Ctrl+Return')}")
        self._cancel_btn.setVisible(False)
        self.refresh_slide()
        self.focus_editor()

    def _slide_info(self) -> Optional[dict]:
        """The slide this card belongs to — the one being edited keeps its
        own, so flipping slides mid-edit can't swap the image under it."""
        page = self._editing.get("page") if self._editing else None
        return self._owner.cloze_slide(page)

    # -------------------------------------------------------------- slide

    def refresh_slide(self):
        """Re-aim at whatever slide the main window is showing."""
        info = self._slide_info()
        self._slide_label.setVisible(bool(self._editing))
        if not info:
            self._slide_label.setText("")
            return
        # The panel says which slide only while editing, where the card's
        # slide can differ from the one on screen. Otherwise the window's own
        # counter, the thumbnail and the deck picker already say it.
        self._slide_label.setText(
            f"from {info['label']}" if self._editing else "")

    # -------------------------------------------------------------- cloze

    def _wrap_cloze(self, same: bool):
        cur = self._text.textCursor()
        if not cur.hasSelection():
            cur.select(QTextCursor.SelectionType.WordUnderCursor)
        # QTextCursor hands back U+2029 for line breaks in a selection
        sel = cur.selectedText().replace("\u2029", "\n")
        if not sel.strip():
            self._say("Select the text to hide first.", ok=False)
            return
        n = card_builder.next_cloze_number(self._text.toPlainText())
        if same:
            n = max(1, n - 1)
        cur.insertText("{{c%d::%s}}" % (n, sel))
        self._text.setTextCursor(cur)
        self._text.setFocus()

    # -------------------------------------------------------- slide text

    def _pull_slide_text(self):
        """Drop the slide's own text into the editor, to wrap rather than
        retype. Appended, never overwritten — the field may already hold a
        card being rewritten."""
        info = self._slide_info()
        text = self._owner.cloze_slide_text(info["page"] if info else None)
        if not text:
            self._say("No text to take from this slide.", ok=False)
            return
        existing = self._text.toPlainText()
        cur = self._text.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        if existing.strip():
            cur.insertText(("" if existing.endswith("\n") else "\n") + text)
        else:
            cur.insertText(text)
        self._text.setTextCursor(cur)
        self._text.setFocus()

    # ---------------------------------------------------------------- add

    def _say(self, msg: str, ok: bool = True):
        self._status.setText(msg)
        self._status.setStyleSheet(
            f"color:{_PURPLE};" if ok else "color:#c0392b;")
        QTimer.singleShot(2600, lambda: self._status.setText("")
                          if self._status.text() == msg else None)

    def say_no_text(self):
        self._say("No text to select on this slide.", ok=False)

    def _add(self):
        """Put the card on the pile. Nothing reaches the collection here —
        cloze cards are written by Create All Cards along with everything
        else, so a session can be closed, resumed and rewritten first."""
        text = self._fields()[0].toPlainText().strip()
        back = self._back.toPlainText().strip() if self._kind == "basic" else None
        if not text and not back:
            self._say("Nothing to add yet.", ok=False)
            return
        if back is not None and not (text and back):
            self._say(f"{'Back' if text else 'Front'} is empty.", ok=False)
            return
        if back is None and not card_builder.has_cloze(text):
            self._say(f"Wrap something first ({_native('Ctrl+Shift+C')}).",
                      ok=False)
            return

        info = self._slide_info()
        editing = self._editing
        card = {
            "uid": editing.get("uid") if editing else uuid.uuid4().hex,
            "nid": editing.get("nid") if editing else None,
            "text": text,
            "extra": self._extra.text() if back is None else "",
            "slide": bool(self._slide_check.isChecked()),
            "page": (editing.get("page") if editing
                     else (info["page"] if info else -1)),
        }
        if back is not None:
            card["back"] = back
        if editing:
            self.reset_editing()
            self._say("Saved")
            self.card_updated.emit(card)
        else:
            self._added += 1
            for field in self._fields():
                field.clear()
            self._extra.clear()
            self.focus_editor()
            self._say(f"Added ({self._added} this session)")
            self.card_created.emit(card)

    # ------------------------------------------------------------ fly-in

    def source_rect(self) -> QRect:
        """Where a new card should appear to come from — the editor itself."""
        field = self._fields()[0]
        return QRect(field.mapTo(self.window(), QPoint(0, 0)), field.size())


def fly_to_chip(host: QWidget, text: str, start: QRect, chip: ClozeChip):
    """Send a copy of the new card from the composer across to its chip.

    The real chip is already in the column at zero opacity holding its place
    in the layout; a throwaway copy does the travelling and hands over on
    landing. Returns the animation — the caller has to keep a reference to
    it or Qt collects it mid-flight.
    """
    end = QRect(chip.mapTo(host, QPoint(0, 0)), chip.size())
    ghost = ClozeChip(text, host,
                      count=card_builder.text_card_count(chip.entry))
    ghost.setGeometry(start)
    ghost.show()
    ghost.raise_()

    anim = QPropertyAnimation(ghost, b"geometry", host)
    anim.setDuration(320)
    anim.setStartValue(start)
    anim.setEndValue(end)
    anim.setEasingCurve(QEasingCurve.Type.InOutCubic)

    def landed():
        # unparent before scheduling the delete — inside a modal dialog a
        # widget still waiting on deleteLater keeps painting where it landed
        ghost.setParent(None)
        ghost.deleteLater()
        # drop the effect rather than just turning it up: a widget wearing a
        # QGraphicsEffect is painted through it, which offsets it under
        # QWidget.render(), and it has nothing left to do once it has landed
        chip.setGraphicsEffect(None)

    anim.finished.connect(landed)
    anim.start()
    return anim
