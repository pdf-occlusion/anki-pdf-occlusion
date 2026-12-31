"""
Interactive canvas for drawing/removing/grouping occlusion boxes.

Box coordinates are stored in original (1×) image space.
Zoom only affects display.

Tools (see set_tool):
  - "draw"   — drag on empty space draws a box
  - "select" — drag on empty space rubber-band selects boxes

Editing:
  - Drag a box to move it (multi-selection moves together)
  - Shift-drag a grouped box to move its whole group together
  - Drag any corner handle of a selected box to resize
  - Drag an edge of a selected box to resize it horizontally or vertically
    only. Edges have no drawn handle — hover one and the cursor changes.
  - With the Select tool, drag the round knob above a selected box, or just
    outside a corner, to rotate the box (a
    multi-selection turns together around its centre); Shift snaps to 15°.
    Draw keeps that space for starting the next box.
  - Arrow keys nudge selected boxes by 1 px (Shift = 10 px)
  - Ctrl+Z / Ctrl+Shift+Z (or Ctrl+Y) undo / redo
  - Ctrl+C / Ctrl+V copy / paste boxes — the clipboard survives slide
    changes, so a repeating layout can be stamped onto every slide
  - Double-click a box to attach a note (goes to the card's Notes field)
  - Pinch (or Ctrl/Cmd+scroll) zooms; the dialog anchors it at the cursor

Grouping:
  - Shift-click boxes to multi-select
  - Press G (or context menu) to group selected boxes → same group ID
  - Shift-DRAW: a box drawn while holding Shift joins the selection's group
    (creating one if needed), so you can sketch a multi-part card in one go
  - Press U (or context menu) to ungroup selected boxes
  - Each group produces one card with ALL boxes in that group masked together
  - Ungrouped boxes each produce their own card

Per-box data (kept in the box dicts, consumed by card_builder):
  - "shape": "rect" | "ellipse"
  - "angle": rotation in degrees, clockwise about the box's centre
  - "mode":  None (follow slide/PDF default) | "ao" | "oa"
  - "note":  free text → card's Notes field
  - "id" / "group_uid": stable UUIDs so a re-created card can be updated
    in place instead of duplicated
"""
import math
import uuid
from typing import Optional

from . import slide_text
from .card_builder import crop_rect, label_fits, label_font_size

from aqt.qt import (
    QWidget, QPainter, QPen, QColor, QRect, QPoint, QPointF,
    QApplication, QPixmap, QImage, Qt, QCursor, QMenu, QAction, QKeyEvent,
    QInputDialog, QEvent, QPolygonF, QFont, QFontMetrics, QTextEdit,
    QTextOption, QFrame, pyqtSignal, QRectF, QFontMetricsF, QToolButton,
    QHBoxLayout, QTimer, QSize,
)

# ------------------------------------------------------------------ colours

# Default mask colour (neutral grey, matching card output for boxes that
# aren't being tested); the dialog overrides it from config via
# set_mask_color() so the editing preview matches the card output.
_DEFAULT_MASK_RGB = (120, 120, 120)

# Fill alpha of the masks while editing. 150 is see-through enough to keep
# the slide readable while drawing; the dialog overrides it from config via
# set_editing_opacity(), and 255 turns building a deck into a recall
# exercise — a box hides what it covers the moment it is drawn. Peek drops
# the fill to _PEEK_ALPHA so placement can be checked without changing the
# setting.
_DEFAULT_EDIT_ALPHA = 150
_PEEK_ALPHA         = 45

# Selection keeps the mask's own grey (a shade darker) and is marked by a
# purple outline and purple handles: purple is the one colour that means
# "this box".
_SEL_BORDER       = QColor(110, 90, 168, 255)
_HANDLE_OUTLINE   = QColor(255, 255, 255, 240)
_HANDLE_SIZE      = 5   # half-size in screen px

_BAND_FILL        = QColor(131, 110, 170, 40)   # rubber-band marquee
_BAND_BORDER      = QColor(131, 110, 170, 220)
_SCAN_SHADE       = QColor(0, 0, 0, 90)         # outside the Detect region
_SCAN_BORDER      = QColor(131, 110, 170, 240)

_BADGE_BG         = QColor(0, 0, 0, 120)
_BADGE_FG         = QColor(255, 255, 255, 230)

# One colour per group index (cycles if > len).
# No purple entry — purple is reserved for ungrouped masks.
_GROUP_PALETTE = [
    (220,  60,  60),   # red
    ( 50, 180,  80),   # green
    ( 60, 120, 220),   # blue
    (220, 160,   0),   # amber
    ( 20, 180, 180),   # teal
    (230,  90, 170),   # pink
    (120, 100,  60),   # olive-brown
    ( 90, 170, 240),   # sky
]

_NUDGE_STEP = 1
_NUDGE_STEP_BIG = 10
_MAX_HISTORY = 100
_DRAG_THRESHOLD = 4   # screen px before a press becomes a drag

# Edge-resize and rotation are hover-only affordances: nothing is drawn for
# them, the cursor is the entire hint. _EDGE_GRAB is the band either side of
# an edge that starts a one-axis resize; _ROT_RING is how far past a corner
# the rotate zone reaches (it starts where the corner handle ends).
_EDGE_GRAB = 5        # screen px
_ROT_RING = 18        # screen px
_ROT_SNAP = 15        # degrees, while Shift is held
# The rotate knob: a small round handle on a short stalk above the top edge
# of a box selected under the Select tool, so rotation can be found without
# hunting for the hover zone past a corner (which still works too).
_KNOB_STALK = 18      # screen px from the top edge to the knob's centre
_KNOB_R = 5           # screen px radius

# handle name -> (anchor corner that stays put, axes the drag is free to change)
_RESIZE_HANDLES = {
    "tl": ("br", "xy"), "tr": ("bl", "xy"),
    "bl": ("tr", "xy"), "br": ("tl", "xy"),
    "l":  ("br", "x"),  "r":  ("tl", "x"),
    "t":  ("br", "y"),  "b":  ("tl", "y"),
}

# outward direction of each handle in the box's own frame, degrees clockwise
# from +x (screen axes, y down). Used to pick a resize cursor that still
# points the right way once the box is rotated.
_HANDLE_DIR = {"l": 180, "r": 0, "t": -90, "b": 90,
               "tl": -135, "tr": -45, "bl": 135, "br": 45}

_MODE_LABELS = {"ao": "AO", "oa": "OA"}


_ANNOT_BG   = QColor(255, 255, 255)
_ANNOT_FG   = QColor(20, 20, 20)
_WORD_SEL = QColor(131, 110, 170, 85)     # selected slide text
_WORD_LINE = QColor(110, 90, 168, 200)
_ANNOT_HINT = QColor(131, 110, 170, 150)   # outline, only while the Text tool is up


# Text colours offered once a text box is selected: ink, red, blue, the accent
ANNOT_COLORS = ("#141414", "#d93025", "#1a73e8", "#6e5aa8")


def annotation_pad(a: dict) -> tuple:
    """Inner padding of a sized text box in image px: (x, y)."""
    size = float(a.get("size") or 0)
    return size * 0.22, size * 0.1


def annotation_text_font(base: QFont, a: dict, zoom: float = 1.0) -> QFont:
    font = QFont(base)
    font.setPixelSize(max(1, round(float(a["size"]) * zoom)))
    font.setBold(bool(a.get("bold")))
    return font


def layout_annotation(a: dict, base: QFont) -> None:
    """Size a text box to its text: one that grows as you type (auto) takes
    the width of its longest line; one dragged to a width wraps inside it.
    Either way the height follows the text, so nothing is ever cut off."""
    if not a.get("size"):
        return
    px, py = annotation_pad(a)
    fm = QFontMetricsF(annotation_text_font(base, a))
    text = a.get("text") or ""
    lines = text.split("\n") if text else [""]
    if a.get("auto"):
        w = max(fm.horizontalAdvance(ln or "X") for ln in lines) + 2 * px + 2
        h = fm.lineSpacing() * len(lines) + 2 * py
    else:
        w = a["w"]
        flags = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
                    | Qt.TextFlag.TextWordWrap)
        need = fm.boundingRect(QRectF(0, 0, max(1, w - 2 * px), 1e6), flags, text or "X")
        h = max(need.height(), fm.lineSpacing()) + 2 * py
    a["w"], a["h"] = int(math.ceil(w)), int(math.ceil(h))


def annotation_rect(a: dict, zoom: float = 1.0) -> QRect:
    return QRect(int(a["x"] * zoom), int(a["y"] * zoom),
                 max(1, int(a["w"] * zoom)), max(1, int(a["h"] * zoom)))


def annotation_font(base: QFont, text: str, inner: QRect) -> QFont:
    """The largest font that fits `text` inside `inner`, wrapped.

    The box is the control: there is no font size to set, it just fills what
    you dragged. Shared with the inline editor so what you type is the size
    you get.
    """
    flags = (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
             | Qt.TextFlag.TextWordWrap)
    font = QFont(base)
    size = max(6, int(inner.height() * 0.8))
    while size > 6:
        font.setPixelSize(size)
        need = QFontMetrics(font).boundingRect(inner, int(flags), text or "X")
        if need.height() <= inner.height() and need.width() <= inner.width():
            break
        size -= 1
    font.setPixelSize(max(6, size))
    return font


def draw_annotation(p: QPainter, a: dict, r: QRect, zoom: float = 1.0):
    """Paint one text annotation into `r`.

    Lives here rather than in the canvas so the slide written onto a card
    and the slide on screen are drawn by the same code — an annotation that
    fits while you type it must still fit on the card.

    The text is sized to the box: it starts at something that would fill the
    height and steps down until it fits, so the box is the control and there
    is no font size to fiddle with.
    """
    text = (a.get("text") or "").strip()
    p.save()
    p.setPen(Qt.PenStyle.NoPen)
    if a.get("bg", True):
        p.setBrush(_ANNOT_BG)
        p.drawRect(r)
    if text and a.get("size"):
        # sized text: the size, weight and colour chosen in the format bar
        px, py = annotation_pad(a)
        inner = QRectF(r).adjusted(px * zoom, py * zoom, -px * zoom, -py * zoom)
        flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        if not a.get("auto"):
            flags |= Qt.TextFlag.TextWordWrap
        p.setFont(annotation_text_font(p.font(), a, zoom))
        p.setPen(QColor(a.get("color") or ANNOT_COLORS[0]))
        p.drawText(inner, int(flags), text)
    elif text:
        flags = (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
                 | Qt.TextFlag.TextWordWrap)
        inner = r.adjusted(4, 2, -4, -2)
        p.setFont(annotation_font(p.font(), text, inner))
        p.setPen(_ANNOT_FG)
        p.drawText(inner, int(flags), text)
    p.restore()


def with_annotations(img: QImage, annots: list) -> QImage:
    """The slide as it actually looks: its own pixels plus any text written
    onto it. This, not the raw render, is what gets occluded, recognised and
    written onto cards, by the PDF Occlusion window and by decks made on the
    website (web_inbox) alike. `img` itself is left as it is."""
    if not annots:
        return img
    out = QImage(img)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    for a in annots:
        draw_annotation(p, a, annotation_rect(a))
    p.end()
    return out


def _group_color(gid: int, selected: bool, alpha: int = 160) -> QColor:
    r, g, b = _GROUP_PALETTE[gid % len(_GROUP_PALETTE)]
    if selected:
        # brighten border when selected
        return QColor(min(r + 40, 255), min(g + 40, 255), min(b + 40, 255),
                      min(alpha + 30, 255))
    return QColor(r, g, b, alpha)


def _pix_to_qpixmap(img: QImage) -> QPixmap:
    return QPixmap.fromImage(img)


def _rot_vec(v: QPointF, deg: float) -> QPointF:
    """Rotate a vector about the origin, clockwise (screen axes, y down)."""
    if not deg:
        return QPointF(v)
    rad = math.radians(deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    return QPointF(v.x() * cos_a - v.y() * sin_a,
                   v.x() * sin_a + v.y() * cos_a)


def _dir_cursor(deg: float) -> QCursor:
    """Resize cursor pointing along an outward direction in degrees."""
    d = deg % 180
    if d < 22.5 or d >= 157.5:
        shape = Qt.CursorShape.SizeHorCursor
    elif d < 67.5:
        shape = Qt.CursorShape.SizeFDiagCursor    # "\\"
    elif d < 112.5:
        shape = Qt.CursorShape.SizeVerCursor
    else:
        shape = Qt.CursorShape.SizeBDiagCursor    # "/"
    return QCursor(shape)


_ROTATE_CURSOR: Optional[QCursor] = None


def _rotate_cursor() -> QCursor:
    """Curved-arrow cursor for the rotate zone, drawn once at first use.

    Qt has no stock rotate cursor and the add-on ships no bitmap for one —
    painting it here keeps it out of build.py's asset list, and lets it be a
    dark arc inside a white halo so it stays visible on masks and slides
    alike."""
    global _ROTATE_CURSOR
    if _ROTATE_CURSOR is None:
        pm = QPixmap(26, 26)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        arc = QRect(6, 6, 14, 14)
        head = QPolygonF([QPointF(19.5, 3.0), QPointF(19.5, 11.0),
                          QPointF(12.5, 7.0)])
        for color, width in ((QColor(255, 255, 255, 240), 5.0),
                             (QColor(35, 35, 35, 245), 2.2)):
            p.setPen(QPen(color, width, Qt.PenStyle.SolidLine,
                          Qt.PenCapStyle.RoundCap))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(arc, -40 * 16, 285 * 16)
            p.setPen(QPen(color, width * 0.6))
            p.setBrush(color)
            p.drawPolygon(head)
        p.end()
        _ROTATE_CURSOR = QCursor(pm, 13, 13)
    return _ROTATE_CURSOR


def _local_handles(r: QRect) -> list[QRect]:
    """Corner-handle rects for an unrotated screen rect (painting only —
    the painter is already rotated when these are drawn)."""
    s = _HANDLE_SIZE
    return [QRect(r.left() - s,  r.top() - s,    s * 2, s * 2),
            QRect(r.right() - s, r.top() - s,    s * 2, s * 2),
            QRect(r.left() - s,  r.bottom() - s, s * 2, s * 2),
            QRect(r.right() - s, r.bottom() - s, s * 2, s * 2)]


# -------------------------------------------------------------------- _Box

class _Box:
    """One occlusion box.

    x/y/w/h are the *unrotated* rectangle in image space; `angle` turns it
    clockwise about its own centre. Keeping the two apart means every edit
    except rotation stays plain rectangle maths, and an unrotated box
    serialises byte-identically to how it always has.
    """

    __slots__ = ("x", "y", "w", "h", "angle", "group", "group_uid",
                 "shape", "mode", "note", "label", "id")

    def __init__(self, x: float, y: float, w: float, h: float,
                 group: Optional[int] = None, group_uid: Optional[str] = None,
                 shape: str = "rect", mode: Optional[str] = None,
                 note: str = "", box_id: Optional[str] = None,
                 angle: float = 0.0, label: str = ""):
        self.x, self.y, self.w, self.h = x, y, w, h
        self.angle = float(angle or 0.0)
        self.group = group
        self.group_uid = group_uid
        self.shape = shape if shape in ("rect", "ellipse") else "rect"
        self.mode = mode if mode in ("ao", "oa") else None
        self.note = note or ""
        self.label = label or ""
        self.id = box_id or uuid.uuid4().hex

    def norm(self) -> "_Box":
        x, y, w, h = self.x, self.y, self.w, self.h
        if w < 0: x += w; w = -w
        if h < 0: y += h; h = -h
        return _Box(x, y, w, h, self.group, self.group_uid,
                    self.shape, self.mode, self.note, self.id, self.angle,
                    self.label)

    def to_dict(self) -> dict:
        n = self.norm()
        d: dict = {"x": int(n.x), "y": int(n.y),
             "w": int(n.w), "h": int(n.h),
             "group": self.group, "group_uid": self.group_uid,
             "shape": self.shape, "mode": self.mode,
             "note": self.note, "id": self.id}
        # Only rotated boxes carry the key, so every card made before
        # rotation existed still round-trips to the exact same dict (and so
        # to the exact same mask SVG — no mass "updated" on the next run).
        if self.angle:
            d["angle"] = round(self.angle, 3)
        # Same reasoning as angle: only labelled boxes carry the key, so
        # every card made before labels existed still round-trips to the
        # identical dict and the identical mask.
        if self.label:
            d["label"] = self.label
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "_Box":
        return cls(d["x"], d["y"], d["w"], d["h"],
                   d.get("group"), d.get("group_uid"),
                   d.get("shape", "rect"), d.get("mode"),
                   d.get("note", ""), d.get("id"),
                   d.get("angle", 0.0), d.get("label", ""))

    # -- geometry ---------------------------------------------------------

    def centre(self) -> QPointF:
        n = self.norm()
        return QPointF(n.x + n.w / 2.0, n.y + n.h / 2.0)

    def to_world(self, pt: QPointF) -> QPointF:
        """Unrotated image point -> where it actually sits on the slide."""
        if not self.angle:
            return QPointF(pt)
        c = self.centre()
        return c + _rot_vec(pt - c, self.angle)

    def to_local(self, pt: QPointF) -> QPointF:
        """Slide point -> the box's own unrotated frame."""
        if not self.angle:
            return QPointF(pt)
        c = self.centre()
        return c + _rot_vec(pt - c, -self.angle)

    def local_corner(self, name: str) -> QPointF:
        n = self.norm()
        return {
            "tl": QPointF(n.x,       n.y),
            "tr": QPointF(n.x + n.w, n.y),
            "bl": QPointF(n.x,       n.y + n.h),
            "br": QPointF(n.x + n.w, n.y + n.h),
        }[name]

    def screen_rect(self, zoom: float) -> QRect:
        """The unrotated rect in screen px — what the painter draws inside
        the rotation transform."""
        n = self.norm()
        return QRect(int(n.x * zoom), int(n.y * zoom),
                     max(1, int(n.w * zoom)), max(1, int(n.h * zoom)))

    def bounds_screen(self, zoom: float) -> QRect:
        """Axis-aligned screen bounds of the box as it actually sits."""
        if not self.angle:
            return self.screen_rect(zoom)
        pts = [self.to_world(self.local_corner(c))
               for c in ("tl", "tr", "bl", "br")]
        xs = [p.x() * zoom for p in pts]
        ys = [p.y() * zoom for p in pts]
        return QRect(int(min(xs)), int(min(ys)),
                     max(1, int(max(xs) - min(xs))),
                     max(1, int(max(ys) - min(ys))))

    def contains_screen(self, sx: int, sy: int, zoom: float) -> bool:
        n = self.norm()
        p = self.to_local(QPointF(sx / zoom, sy / zoom))
        return (n.x <= p.x() <= n.x + n.w) and (n.y <= p.y() <= n.y + n.h)

    def corner_points(self, zoom: float) -> dict[str, QPoint]:
        """Where the four corners land on screen, rotation included."""
        out = {}
        for name in ("tl", "tr", "bl", "br"):
            w = self.to_world(self.local_corner(name))
            out[name] = QPoint(int(round(w.x() * zoom)), int(round(w.y() * zoom)))
        return out

    def corner_handles(self, zoom: float) -> dict[str, QRect]:
        """Screen rects for the four corner resize handles (hit testing)."""
        s = _HANDLE_SIZE
        return {name: QRect(p.x() - s, p.y() - s, s * 2, s * 2)
                for name, p in self.corner_points(zoom).items()}

    def edge_at(self, sx: int, sy: int, zoom: float,
                outside: bool = True) -> Optional[str]:
        """Which edge ("l"/"r"/"t"/"b") a screen point is grabbing, if any.

        Measured in the box's own frame, so a rotated box's edges are still
        grabbable along their real, slanted position. The corners are left
        to the corner handles.

        `outside` is off under the Draw tool: there the band must stay inside
        the box, or starting a new box a few px below the one just drawn
        would resize it instead of drawing.
        """
        n = self.norm()
        p = self.to_local(QPointF(sx / zoom, sy / zoom))
        g = _EDGE_GRAB / zoom
        out = g if outside else 0.0
        if not (n.x - out <= p.x() <= n.x + n.w + out
                and n.y - out <= p.y() <= n.y + n.h + out):
            return None
        x_edge, x_d = (("l", abs(p.x() - n.x))
                       if abs(p.x() - n.x) <= abs(p.x() - (n.x + n.w))
                       else ("r", abs(p.x() - (n.x + n.w))))
        y_edge, y_d = (("t", abs(p.y() - n.y))
                       if abs(p.y() - n.y) <= abs(p.y() - (n.y + n.h))
                       else ("b", abs(p.y() - (n.y + n.h))))
        if x_d <= g and y_d <= g:
            return None          # corner territory
        if x_d <= g:
            return x_edge
        if y_d <= g:
            return y_edge
        return None

    def rotate_corner_at(self, sx: int, sy: int, zoom: float) -> Optional[str]:
        """Corner whose rotate ring a screen point is in.

        The ring is the patch of empty slide just diagonally outside a
        corner — past the corner handle, and never over the box itself or
        an edge's grab band, so it can't steal a move or a resize.
        """
        if self.contains_screen(sx, sy, zoom) or self.edge_at(sx, sy, zoom):
            return None
        best, best_d = None, None
        for name, pt in self.corner_points(zoom).items():
            d = math.hypot(sx - pt.x(), sy - pt.y())
            if d <= _ROT_RING and (best_d is None or d < best_d):
                best, best_d = name, d
        return best

    def knob_point(self, zoom: float) -> QPoint:
        """Screen centre of the rotate knob, which turns with the box."""
        n = self.norm()
        local = QPointF(n.x + n.w / 2.0, n.y - _KNOB_STALK / zoom)
        w = self.to_world(local)
        return QPoint(int(round(w.x() * zoom)), int(round(w.y() * zoom)))

    def knob_at(self, sx: int, sy: int, zoom: float) -> bool:
        k = self.knob_point(zoom)
        return math.hypot(sx - k.x(), sy - k.y()) <= _KNOB_R + 3


# ---------------------------------------------------------- OcclusionCanvas

def _night() -> bool:
    try:
        from aqt.theme import theme_manager
        return bool(theme_manager.night_mode)
    except Exception:   # noqa: BLE001
        return False


class _Swatch(QToolButton):
    """A round colour chip; a ring shows the one in use."""

    def __init__(self, color: str, parent=None):
        super().__init__(parent)
        self.color = color
        self.setCheckable(True)
        self.setFixedSize(26, 26)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        c = QRectF(self.rect()).center()
        if self.isChecked():
            p.setPen(QPen(QColor(self.color), 1.6))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(c, 10.5, 10.5)
        p.setPen(QPen(QColor(255, 255, 255, 90 if _night() else 0), 1))
        p.setBrush(QColor(self.color))
        p.drawEllipse(c, 7, 7)
        p.end()


class _GlyphButton(QToolButton):
    """A format button drawn as a glyph: small A, large A, bold B, or the
    white chip that stands for the text's background."""

    def __init__(self, kind: str, parent=None, checkable=False):
        super().__init__(parent)
        self.kind = kind
        self.setCheckable(checkable)
        self.setFixedSize(30, 26)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAutoRaise(True)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        night = _night()
        ink = QColor("#e8e8ed" if night else "#1d1d1f")
        r = QRectF(self.rect())
        if self.isChecked() or self.underMouse():
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 30) if night else QColor(0, 0, 0, 18 if self.underMouse() and not self.isChecked() else 26))
            p.drawRoundedRect(r.adjusted(1, 1, -1, -1), 6, 6)
        f = QFont(self.font())
        if self.kind in ("smaller", "larger", "bold"):
            f.setPixelSize({"smaller": 11, "larger": 16, "bold": 15}[self.kind])
            f.setBold(self.kind == "bold")
            p.setFont(f)
            p.setPen(ink)
            p.drawText(r, int(Qt.AlignmentFlag.AlignCenter), "B" if self.kind == "bold" else "A")
        elif self.kind == "bg":
            box = QRectF(r.center().x() - 8, r.center().y() - 7, 16, 14)
            p.setPen(QPen(ink, 1.2))
            p.setBrush(QColor(255, 255, 255) if self.isChecked() else Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(box, 3, 3)
            if not self.isChecked():
                p.setPen(QPen(ink, 1.2, Qt.PenStyle.DotLine))
                p.drawLine(box.bottomLeft(), box.topRight())
            f.setPixelSize(10); f.setBold(True); p.setFont(f)
            p.setPen(QColor("#141414") if self.isChecked() else ink)
            p.drawText(box, int(Qt.AlignmentFlag.AlignCenter), "T")
        p.end()


class _TextBar(QFrame):
    """Format bar that floats above the selected text box. It only exists
    while a text box is selected, so the Text tool itself stays one click."""

    def __init__(self, canvas):
        super().__init__(canvas)
        self.canvas = canvas
        self.setObjectName("textBar")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        row = QHBoxLayout(self)
        row.setContentsMargins(5, 4, 5, 4)
        row.setSpacing(1)
        self.smaller = _GlyphButton("smaller", self)
        self.larger = _GlyphButton("larger", self)
        self.bold = _GlyphButton("bold", self, checkable=True)
        self.bg = _GlyphButton("bg", self, checkable=True)
        self.smaller.setToolTip("Smaller")
        self.larger.setToolTip("Larger")
        self.bold.setToolTip("Bold")
        self.bg.setToolTip("Background")
        for b in (self.smaller, self.larger, self.bold):
            row.addWidget(b)
        row.addSpacing(6)
        self.swatches = []
        for c in ANNOT_COLORS:
            sw = _Swatch(c, self)
            sw.clicked.connect(lambda _=False, c=c: canvas._format_annot(color=c))
            row.addWidget(sw)
            self.swatches.append(sw)
        row.addSpacing(6)
        row.addWidget(self.bg)
        self.smaller.clicked.connect(lambda: canvas._format_annot(step=-1))
        self.larger.clicked.connect(lambda: canvas._format_annot(step=1))
        self.bold.clicked.connect(lambda: canvas._format_annot(bold="toggle"))
        self.bg.clicked.connect(lambda: canvas._format_annot(bg="toggle"))
        self.restyle()
        self.hide()

    def restyle(self):
        night = _night()
        self.setStyleSheet(
            "#textBar{background:%s; border:1px solid %s; border-radius:9px;}"
            % (("#2c2c2e", "#3a3a3c") if night else ("#ffffff", "#d9d9de")))

    def show_for(self, a: dict):
        state = (bool(a.get("bold")), bool(a.get("bg", True)), (a.get("color") or "").lower())
        if state == getattr(self, "_state", None):
            return      # nothing changed: touching the buttons would repaint the slide
        self._state = state
        self.bold.setChecked(bool(a.get("bold")))
        self.bg.setChecked(bool(a.get("bg", True)))
        for sw in self.swatches:
            sw.setChecked(sw.color.lower() == (a.get("color") or ANNOT_COLORS[0]).lower())
            sw.update()
        self.adjustSize()


class OcclusionCanvas(QWidget):
    # Emitted whenever boxes change so the dialog can update the card counter
    boxes_changed = pyqtSignal()
    # Emitted with -1/+1 when Left/Right is pressed with no selection —
    # the dialog flips slides. (Arrows nudge when boxes are selected, so
    # slide navigation can't be a window-level shortcut.)
    slide_nav = pyqtSignal(int)
    # Pinch / Ctrl+scroll: (zoom delta, cursor position in canvas coords).
    # The dialog owns zoom state, so it applies the change and re-anchors.
    zoom_gesture = pyqtSignal(float, QPoint)
    # a region was dragged out for the Detect button: x, y, w, h in image px
    scan_region = pyqtSignal(float, float, float, float)
    scan_cancelled = pyqtSignal()
    crops_changed = pyqtSignal()
    # selecting the slide's words, for text cards: the selection changed
    # (finished, or cleared), and it being slid somewhere, in global px
    words_selected = pyqtSignal()
    words_sliding = pyqtSignal(QPoint)
    words_dropped = pyqtSignal(QPoint)
    words_cloze = pyqtSignal()      # Ctrl+Shift+C on the slide
    # Text tool clicked an occlusion box: edit the label written across it
    label_activated = pyqtSignal(str)
    annotations_changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pixmap: Optional[QPixmap] = None
        self._orig_w = 0
        self._orig_h = 0
        self._zoom: float = 1.0
        self._render_scale: float = 1.0
        self._boxes: list[_Box] = []
        self._selected: set[_Box] = set()
        self._next_gid: int = 0   # monotonic group-id counter
        self._tool: str = "draw"
        self._edit_alpha = _DEFAULT_EDIT_ALPHA
        self._peeking = False
        self.set_mask_color(_DEFAULT_MASK_RGB)

        # undo/redo — per slide, reset on set_image
        self._undo: list[list[dict]] = []
        self._redo: list[list[dict]] = []
        self._pre_drag: Optional[list[dict]] = None
        self._nudging = False   # coalesce consecutive arrow-key nudges

        # clipboard survives slide changes (same canvas instance is reused)
        self._clipboard: list[dict] = []

        # interaction state
        self._drawing = False
        self._banding = False           # rubber-band selection (select tool)
        self._band_base_sel: set = set()
        # Detect arms the canvas for one region drag and then stands down.
        self._word_lines: list = []     # the slide's text, while the words tool is up
        self._word_sel: list = []
        self._word_from = None          # the word a selecting drag began at
        self._word_slide = None         # None, or whether a drag of the selection has moved
        self._crop_armed = False      # the armed drag marks a crop, not a Detect region
        self._crops: list = []
        self._scan_armed = False
        self._scanning = False
        self._texting = False           # dragging out a new text box
        self._annots: list = []         # text written onto the slide itself
        self._annot_sel: Optional[str] = None    # the one showing handles
        self._annot_move: Optional[dict] = None
        self._annot_resize: Optional[tuple] = None   # (annot, corner)
        self._annot_press: Optional[tuple] = None    # (annot, ipos, moved)
        self._editor: Optional[QTextEdit] = None
        self._textbar: Optional[_TextBar] = None
        self._editing: Optional[tuple] = None        # ("annot"|"label", id)
        self._draw_shift = False        # Shift held when the draw started
        self._drag_start: Optional[QPointF] = None
        self._drag_current: Optional[QPointF] = None
        self._resizing: Optional[_Box] = None
        self._resize_anchor: Optional[QPointF] = None   # fixed point, slide coords
        self._resize_free = "xy"        # axes this drag may change
        self._resize_fixed = (0.0, 0.0) # signed extent of the axes it may not
        self._resize_angle = 0.0
        self._rotating: Optional[list] = None   # [(box, centre0, angle0), …]
        self._rot_pivot: Optional[QPointF] = None
        self._rot_start = 0.0
        self._moving: Optional[_Box] = None
        self._move_offset = QPointF(0, 0)
        self._press_spos: Optional[QPoint] = None
        self._drag_started = False
        self._shift_press_box: Optional[_Box] = None

        self.setMouseTracking(True)
        self.setCursor(QCursor(Qt.CursorShape.CrossCursor))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # paints every pixel itself, so a repaint never drags the backdrop
        # behind it (and its shadow) along
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)

    # ---------------------------------------------------------------- public

    def has_image(self) -> bool:
        return self._pixmap is not None

    def set_mask_color(self, rgb: tuple):
        """Match the editing preview to the configured card mask colour."""
        self._mask_rgb = tuple(rgb[:3])
        self._rebuild_mask_colors()

    def set_editing_opacity(self, alpha: int):
        """Fill alpha (0-255) of the masks on the canvas.

        Separate from the card's mask_opacity: this one only governs what
        the slide looks like while boxes are being drawn.
        """
        self._edit_alpha = max(0, min(255, int(alpha)))
        self._rebuild_mask_colors()
        self.update()

    def set_peeking(self, on: bool):
        """See through the masks for a moment to check where they landed.

        Only ever makes them more transparent, so it stays a peek even when
        the configured opacity is already low.
        """
        on = bool(on)
        if on == self._peeking:
            return
        self._peeking = on
        self._rebuild_mask_colors()
        self.update()

    def peeking(self) -> bool:
        return self._peeking

    def _fill_alpha(self) -> int:
        if self._peeking:
            return min(_PEEK_ALPHA, self._edit_alpha)
        return self._edit_alpha

    def _rebuild_mask_colors(self):
        """Every mask fill honours one alpha, so an opaque canvas really is
        opaque — selection and grouping stay legible through colour, the
        borders and the handles rather than through transparency."""
        r, g, b = self._mask_rgb
        a = self._fill_alpha()
        self._ungrouped_fill = QColor(r, g, b, a)
        self._ungrouped_border = QColor(
            int(r * 0.6), int(g * 0.6), int(b * 0.6), 225)
        self._sel_fill = QColor(int(r * 0.85), int(g * 0.85), int(b * 0.85), a)

    def set_tool(self, tool: str):
        """Active tool: "draw" (boxes), "select" (marquee), "text" (annotations),
        "words" (selecting the slide's own text)."""
        if tool in ("draw", "select", "text", "words"):
            if tool != "words":
                self.clear_words()
            self._tool = tool
            self._update_cursor()
            self.update()   # the Text tool outlines what it can edit

    # ------------------------------------------------------- slide words
    #
    # The "words" tool, up while the text card panel is: a drag selects the
    # slide's own text as it would in a PDF reader, and a drag that starts on
    # the selection slides it out (to the panel).

    def set_words(self, lines: list):
        """The slide's text, as slide_text's lines."""
        self._word_lines = lines
        self.clear_words()

    def has_words(self) -> bool:
        return bool(self._word_lines)

    def word_selection(self) -> tuple:
        """(lines, selection), for slide_text."""
        return self._word_lines, list(self._word_sel)

    def words_rect(self) -> QRect:
        """The selection, in widget px."""
        out = QRect()
        for x0, y0, x1, y1 in slide_text.highlight(self._word_lines, self._word_sel):
            out = out.united(QRectF(x0 * self._disp, y0 * self._disp,
                                    (x1 - x0) * self._disp, (y1 - y0) * self._disp).toRect())
        return out

    def clear_words(self):
        self._word_from = None
        self._word_slide = None
        if self._word_sel:
            self._word_sel = []
            self.update()
            self.words_selected.emit()

    def _on_selection(self, p) -> bool:
        return any(x0 <= p.x() <= x1 and y0 <= p.y() <= y1 for x0, y0, x1, y1
                   in slide_text.highlight(self._word_lines, self._word_sel))

    def _words_press(self, spos: QPoint):
        p = self._to_img(spos)
        self._press_spos = spos
        if self._on_selection(p):
            self._word_slide = False        # True once it has moved
            return
        self.clear_words()
        self._word_from = slide_text.nearest(self._word_lines, p.x(), p.y())

    def _words_move(self, event):
        spos = event.pos()
        far = (spos - self._press_spos).manhattanLength() >= 5
        if self._word_slide is not None:
            if far or self._word_slide:
                self._word_slide = True
                self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))
                self.words_sliding.emit(self.mapToGlobal(spos))
        elif self._word_from is not None and (far or self._word_sel):
            p = self._to_img(spos)
            to = slide_text.nearest(self._word_lines, p.x(), p.y())
            self._word_sel = slide_text.between(self._word_lines, self._word_from, to)
            self.update()

    def _words_release(self, spos: QPoint):
        slid, start = self._word_slide, self._word_from
        self._word_slide = self._word_from = None
        if slid:
            self.words_dropped.emit(self.mapToGlobal(spos))
        elif slid is False:                 # a click on the selection
            self.clear_words()
        elif start is not None:
            if not self._word_sel:          # a click: the word under it
                p = self._to_img(spos)
                hit = slide_text.word_at(self._word_lines, p.x(), p.y(), 6)
                self._word_sel = [hit] if hit else []
            self.update()
            if self._word_sel:
                self.words_selected.emit()
        self._words_hover(spos)

    def _words_hover(self, spos: QPoint):
        p = self._to_img(spos)
        self.setCursor(QCursor(
            Qt.CursorShape.OpenHandCursor if self._on_selection(p)
            else Qt.CursorShape.IBeamCursor
            if slide_text.word_at(self._word_lines, p.x(), p.y(), 6)
            else Qt.CursorShape.ArrowCursor))

    def _update_cursor(self):
        """The resting cursor for the current mode."""
        self.setCursor(QCursor(
            Qt.CursorShape.CrossCursor
            if (self._scan_armed or self._tool in ("draw", "text"))
            else Qt.CursorShape.ArrowCursor))

    def tool(self) -> str:
        return self._tool

    def set_image(self, img: QImage, boxes: list[dict], render_scale: float = 1.0):
        self._pixmap = _pix_to_qpixmap(img)
        self._pixmap_gen = getattr(self, "_pixmap_gen", 0) + 1
        self._orig_w = img.width()
        self._orig_h = img.height()
        self._render_scale = max(render_scale, 0.01)
        self._boxes = [_Box.from_dict(d) for d in boxes]
        self._selected = set()
        self._undo.clear()
        self._redo.clear()
        self._nudging = False
        self._scan_armed = False
        self._scanning = False
        self._crop_armed = False
        self._word_lines = []
        self._word_sel = []
        self._word_from = self._word_slide = None
        self._annot_sel = None
        self._editing = None
        if self._editor is not None:
            self._editor.hide()
        # keep _next_gid monotonic across slides so IDs never collide
        existing_gids = [b.group for b in self._boxes if b.group is not None]
        if existing_gids:
            self._next_gid = max(existing_gids) + 1
        self._apply_size()
        self.update()

    def get_boxes(self) -> list[dict]:
        return [b.to_dict() for b in self._boxes]

    def label_fits_box(self, box_id: str) -> bool:
        """Is that box big enough to show a label? The rule is card_builder's,
        so what you are allowed to type is exactly what will show."""
        box = next((b for b in self._boxes if b.id == box_id), None)
        if box is None:
            return False
        n = box.norm()
        return label_fits(n.w, n.h, self._orig_h)

    def box_label(self, box_id: str) -> str:
        box = next((b for b in self._boxes if b.id == box_id), None)
        return box.label if box else ""

    def set_box_label(self, box_id: str, text: str):
        box = next((b for b in self._boxes if b.id == box_id), None)
        if box is None or box.label == text:
            return
        self._push_undo()
        box.label = text
        self.boxes_changed.emit()
        self.update()

    # ------------------------------------------------------- inline editing
    #
    # Text is typed where it lands, not into a dialog. The editor is a real
    # QTextEdit parked over the thing being edited, so the caret, the
    # selection, undo inside the field and IME all work the way they do
    # everywhere else — none of which a modal prompt was buying us.

    def _editor_widget(self) -> QTextEdit:
        if self._editor is None:
            ed = QTextEdit(self)
            ed.setAcceptRichText(False)
            ed.setFrameShape(QFrame.Shape.NoFrame)
            ed.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            ed.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            ed.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
            ed.installEventFilter(self)
            ed.textChanged.connect(self._on_editor_text)
            ed.hide()
            self._editor = ed
        return self._editor

    def _default_text_size(self) -> int:
        """Body-text size of a slide, in image px."""
        return max(8, round((self._orig_h or 600) * 0.034))

    def _sized(self, a: dict) -> dict:
        """Give a text box made before sizes existed the size it shows at, so
        formatting it never makes it jump."""
        if not a.get("size"):
            r = annotation_rect(a, 1.0)
            font = annotation_font(self.font(), a.get("text") or "X", r.adjusted(4, 2, -4, -2))
            a["size"] = max(6, font.pixelSize())
            a["auto"] = False
            layout_annotation(a, self.font())
        return a

    def _style_editor(self, a: dict):
        """Make the editor look exactly like the finished text."""
        ed = self._editor_widget()
        px, py = annotation_pad(a)
        d = self._disp
        bg = "#ffffff" if a.get("bg", True) else "transparent"
        ed.setStyleSheet(
            "QTextEdit{background:%s; color:%s; border:1px dashed %s;"
            " padding:%dpx %dpx;}" % (bg, a.get("color") or ANNOT_COLORS[0],
                                      _ANNOT_HINT.name(), max(0, round(py * d) - 1),
                                      max(0, round(px * d) - 1)))
        ed.setFont(annotation_text_font(self.font(), a, d))
        ed.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap if a.get("auto")
                           else QTextEdit.LineWrapMode.WidgetWidth)
        ed.setGeometry(annotation_rect(a, d))

    def _on_editor_text(self):
        """Typing reflows the box as you go."""
        if not self._editing or self._editing[0] != "annot":
            return
        a = self._annot_by_id(self._editing[1])
        if a is None or not a.get("size"):
            return
        a["text"] = self._editor.toPlainText()
        layout_annotation(a, self.font())
        self._editor.setGeometry(annotation_rect(a, self._disp))
        self._sync_textbar()

    def _begin_edit(self, kind: str, ident: str):
        self._commit_edit()
        if kind == "annot":
            a = self._annot_by_id(ident)
            if a is None:
                return
            self._sized(a)
            self._edit_orig = a.get("text", "")
            ed = self._editor_widget()
            ed.document().setDocumentMargin(0)
            self._editing = (kind, ident)
            ed.blockSignals(True)
            ed.setPlainText(a.get("text", ""))
            ed.blockSignals(False)
            self._style_editor(a)
            ed.selectAll()
            ed.show()
            ed.raise_()
            ed.setFocus(Qt.FocusReason.OtherFocusReason)
            self._annot_sel = ident
            self._sync_textbar()
            self.update()
            return
        else:
            box = next((b for b in self._boxes if b.id == ident), None)
            if box is None:
                return
            r = box.norm().screen_rect(self._disp)
            text = box.label
            font = QFont(self.font())
            font.setBold(True)
            font.setPixelSize(max(7, int(label_font_size(self._orig_h)
                                         * self._disp)))
            css = ("background:rgba(20,20,20,0.72); color:#ffffff;"
                   " border:1px solid rgba(255,255,255,0.5);")
            align = Qt.AlignmentFlag.AlignCenter

        ed = self._editor_widget()
        ed.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        ed.setStyleSheet(css)
        ed.setFont(font)
        ed.setPlainText(text)
        ed.setGeometry(r)
        ed.setAlignment(align)
        ed.selectAll()
        ed.show()
        ed.raise_()
        ed.setFocus(Qt.FocusReason.OtherFocusReason)
        self._editing = (kind, ident)
        self.update()

    def commit_edit(self):
        """Take whatever is still being typed, before the dialog reads the
        slide's boxes and text. The editor only commits itself on losing
        focus, and the slide buttons never take focus, so without this a
        Next/Prev mid-sentence threw the text away."""
        self._commit_edit()

    def _commit_edit(self):
        """Take what was typed. Empty means the thing goes away."""
        if not self._editing or self._editor is None:
            return
        kind, ident = self._editing
        text = self._editor.toPlainText().strip()
        self._editing = None
        self._editor.hide()
        if kind == "annot":
            a = self._annot_by_id(ident)
            if a is None:
                return
            if text:
                a["text"] = text
                layout_annotation(a, self.font())
                if getattr(self, "_edit_orig", None) != text:
                    self.annotations_changed.emit()
            else:
                self._annots = [x for x in self._annots if x["id"] != ident]
                if self._annot_sel == ident:
                    self._annot_sel = None
                self.annotations_changed.emit()
        else:
            self.set_box_label(ident, text)
        if kind == "annot" and self._tool != "text":
            # typed into from Select: nothing stays selected once you're done
            self._annot_sel = None
            self._sync_textbar()
        self.update()

    def eventFilter(self, obj, ev):
        if obj is self._editor and self._editing:
            if ev.type() == QEvent.Type.FocusOut:
                self._commit_edit()
            elif ev.type() == QEvent.Type.KeyPress:
                k = ev.key()
                mods = ev.modifiers()
                cmd = mods & (Qt.KeyboardModifier.ControlModifier
                              | Qt.KeyboardModifier.MetaModifier)
                if self._editing[0] == "annot" and cmd:
                    # the format bar's buttons, from the keyboard
                    if k == Qt.Key.Key_B:
                        self._format_annot(bold="toggle")
                        return True
                    if k in (Qt.Key.Key_Greater, Qt.Key.Key_Period) and mods & Qt.KeyboardModifier.ShiftModifier:
                        self._format_annot(step=1)
                        return True
                    if k in (Qt.Key.Key_Less, Qt.Key.Key_Comma) and mods & Qt.KeyboardModifier.ShiftModifier:
                        self._format_annot(step=-1)
                        return True
                if k == Qt.Key.Key_Escape or (
                        k in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                        and mods & (Qt.KeyboardModifier.ControlModifier
                                    | Qt.KeyboardModifier.MetaModifier)):
                    self._commit_edit()
                    self.setFocus()
                    return True
                if (k in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                        and self._editing[0] == "label"):
                    # a label is one line by definition
                    self._commit_edit()
                    self.setFocus()
                    return True
        return super().eventFilter(obj, ev)

    # ---------------------------------------------------------- format bar
    def _sync_textbar(self):
        """Show the format bar above the selected text box, or hide it."""
        typing = bool(self._editing and self._editing[0] == "annot")
        a = self._annot_by_id(self._annot_sel) if ((self._tool == "text" or typing) and self._annot_sel) else None
        if a is None or not self.isVisible():
            if self._textbar is not None and self._textbar.isVisible():
                self._textbar.hide()
            return
        if self._textbar is None:
            self._textbar = _TextBar(self)
            # a click on the bar must not reach the slide under it
            self._textbar.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        bar = self._textbar
        # clicking the bar leaves the cursor in the text: were focus to go to the
        # slide, the edit would end and outside the Text tool deselect the text box
        # before the button acted on it
        bar.setFocusProxy(self._editor)
        if not bar.isVisible():
            bar.restyle()
        bar.show_for(a)
        r = annotation_rect(a, self._disp)
        x = r.center().x() - bar.width() // 2
        y = r.top() - bar.height() - 10
        if y < 4:
            y = r.bottom() + 10
        x = max(4, min(x, self.width() - bar.width() - 4))
        if bar.pos() != QPoint(x, y):
            bar.move(x, y)
        if not bar.isVisible():
            bar.show()
            bar.raise_()

    def _format_annot(self, step: int = 0, bold=None, color=None, bg=None):
        """Apply a format-bar change to the selected text box."""
        kind = "size" if step else "bold" if bold else "color" if color else "background"
        seen = getattr(OcclusionCanvas, "_format_seen", set())
        if kind not in seen:            # once per kind per Anki session
            seen.add(kind)
            OcclusionCanvas._format_seen = seen
            try:
                from . import telemetry
                telemetry.track("text_format", kind=kind)
            except Exception:   # noqa: BLE001
                pass
        a = self._annot_by_id(self._annot_sel) if self._annot_sel else None
        if a is None:
            return
        self._sized(a)
        if step:
            # sizes step by about an eighth, so a few clicks cover title to footnote
            size = float(a["size"])
            a["size"] = max(6, round(size * (1.125 if step > 0 else 1 / 1.125)))
            if a["size"] == round(size):
                a["size"] += 1 if step > 0 else -1
        if bold == "toggle":
            a["bold"] = not a.get("bold")
        if color:
            a["color"] = color
        if bg == "toggle":
            a["bg"] = not a.get("bg", True)
        if self._editing and self._editing[0] == "annot" and self._editing[1] == a["id"]:
            a["text"] = self._editor.toPlainText()
            layout_annotation(a, self.font())
            self._style_editor(a)
            self._editor.setFocus()
        else:
            layout_annotation(a, self.font())
        self.annotations_changed.emit()
        self._sync_textbar()
        self.update()

    def _commit_annots(self):
        self.annotations_changed.emit()
        self.update()

    def _delete_annot(self):
        if not self._annot_sel:
            return False
        self._annots = [a for a in self._annots if a["id"] != self._annot_sel]
        self._annot_sel = None
        self._commit_annots()
        return True

    def _annot_by_id(self, ident: str) -> Optional[dict]:
        return next((a for a in self._annots if a["id"] == ident), None)

    def _annot_handle_at(self, spos: QPoint):
        """Which corner of the selected annotation a point is grabbing."""
        if not self._annot_sel:
            return None, None
        a = self._annot_by_id(self._annot_sel)
        if a is None:
            return None, None
        r = annotation_rect(a, self._disp)
        s = _HANDLE_SIZE
        corners = {"tl": r.topLeft(), "tr": r.topRight(),
                   "bl": r.bottomLeft(), "br": r.bottomRight()}
        for name, pt in corners.items():
            if QRect(pt.x() - s, pt.y() - s, s * 2, s * 2).contains(spos):
                return a, name
        return None, None

    def annotations(self) -> list:
        return [dict(a) for a in self._annots]

    def set_annotations(self, annots: list):
        """Text written onto this slide. Not boxes — these are part of the
        picture, and an occlusion box can be drawn over one like anything
        else printed on the slide."""
        self._annots = list(annots or [])
        self.update()

    def crops(self) -> list:
        return [dict(c) for c in self._crops]

    def set_crops(self, crops: list):
        """Parts of this slide that cards are cropped to: a card whose boxes
        sit inside one shows only that part."""
        self._crops = [dict(c) for c in crops or []]
        self.update()

    def arm_crop(self):
        """The next drag marks a crop, dimmed and cancelled as Detect's is."""
        self.arm_scan(True)
        self._crop_armed = True

    def _crop_at(self, spos: QPoint) -> Optional[dict]:
        """The smallest crop under the pointer, the one its cards use."""
        p = self._to_img(spos)
        here = [c for c in self._crops
                if c["x"] <= p.x() <= c["x"] + c["w"]
                and c["y"] <= p.y() <= c["y"] + c["h"]]
        return min(here, key=lambda c: c["w"] * c["h"]) if here else None

    def _remove_crop(self, crop: dict):
        self._crops = [c for c in self._crops if c is not crop]
        self.crops_changed.emit()
        self.update()

    def set_zoom(self, zoom: float):
        self._zoom = max(0.1, min(4.0, zoom))
        self._apply_size()
        self.update()

    def zoom(self) -> float:
        return self._zoom

    def group_selected(self):
        """Assign selected boxes to a new shared group."""
        if len(self._selected) < 2:
            return
        # Already exactly one whole group? Nothing to do — this also makes a
        # held-down G key (auto-repeat) harmless instead of minting a fresh
        # group id on every repeat.
        sel_gids = {b.group for b in self._selected}
        if len(sel_gids) == 1 and None not in sel_gids:
            gid = next(iter(sel_gids))
            if self._selected == {b for b in self._boxes if b.group == gid}:
                return
        self._push_undo()
        gid = self._next_gid
        self._next_gid += 1
        guid = uuid.uuid4().hex
        for b in self._selected:
            b.group = gid
            b.group_uid = guid
        self.boxes_changed.emit()
        self.update()

    def ungroup_selected(self):
        """Remove group membership from selected boxes."""
        if not any(b.group is not None for b in self._selected):
            return
        self._push_undo()
        for b in self._selected:
            b.group = None
            b.group_uid = None
        self.boxes_changed.emit()
        self.update()

    def select_all(self):
        self._selected = set(self._boxes)
        self.update()

    def select_region(self, box_id: Optional[str] = None,
                      group_uid: Optional[str] = None):
        """Select the box / group backing a specific card (Browse → edit)."""
        if box_id is not None:
            self._selected = {b for b in self._boxes if b.id == box_id}
        elif group_uid is not None:
            self._selected = {b for b in self._boxes if b.group_uid == group_uid}
        self.update()

    def selection_count(self) -> int:
        return len(self._selected)

    def arm_scan(self, on: bool = True):
        """Wait for one region to be dragged out, for the Detect button.

        While armed the canvas does nothing else — no drawing, no selecting,
        no moving a box out from under the drag — because the whole point is
        that the next drag says where to look and nothing else.
        """
        self._scan_armed = bool(on)
        self._scanning = False
        self._crop_armed = False
        self._drag_start = None
        self._drag_current = None
        self._update_cursor()
        self.update()

    def scan_armed(self) -> bool:
        return self._scan_armed and not self._crop_armed

    def _cancel_scan(self):
        was = self._scan_armed
        self._scan_armed = False
        self._scanning = False
        self._crop_armed = False
        self._drag_start = None
        self._drag_current = None
        self._update_cursor()
        self.update()
        if was:
            self.scan_cancelled.emit()

    def add_boxes(self, dicts: list[dict], select: bool = False):
        """Add boxes programmatically (detection), as one undo step.

        The selection is cleared unless asked for, and detection does not
        ask: dropping a run's own output into the selection would put every
        box it just made one stray G or Delete away from being changed at
        once.
        """
        if not dicts:
            return
        self._push_undo()
        added = []
        for d in dicts:
            box = _Box.from_dict(d)
            self._boxes.append(box)
            added.append(box)
        self._selected = set(added) if select else set()
        self.boxes_changed.emit()
        self.update()

    def replace_boxes(self, remove_ids: set, dicts: list[dict],
                      select: bool = False):
        """Swap one set of boxes for another in a single undo step.

        Detection uses this for both halves of its job: dropping the region
        box it just scanned inside, and undoing itself when its button is
        switched back off.

        The selection is cleared unless asked for, and detection does not ask.
        What is selected is what the detect buttons read as their scan region,
        so leaving a run's own output selected would make the next detect
        click scope itself to the boxes the last one just made — and a stray
        G or Delete would hit all of them at once.
        """
        if not remove_ids and not dicts:
            return
        self._push_undo()
        if remove_ids:
            self._boxes = [b for b in self._boxes if b.id not in remove_ids]
        added = []
        for d in dicts:
            box = _Box.from_dict(d)
            self._boxes.append(box)
            added.append(box)
        self._selected = set(added) if (added and select) else set()
        self.boxes_changed.emit()
        self.update()

    def set_mode_selected(self, mode: Optional[str]):
        """Occlusion-mode override for the selected region(s).

        Applied to every member of any group touched, so a region always
        has one consistent mode."""
        targets = self._expand_to_groups(self._selected)
        if not targets:
            return
        self._push_undo()
        for b in targets:
            b.mode = mode
        self.boxes_changed.emit()
        self.update()

    def reset_rotation_selected(self):
        """Straighten every selected box (getting back to exactly 0° by
        dragging is fiddly, so there has to be a way back that isn't a drag)."""
        turned = [b for b in self._selected if b.angle]
        if not turned:
            return
        self._push_undo()
        for b in turned:
            b.angle = 0.0
        self.boxes_changed.emit()
        self.update()

    def edit_note_selected(self):
        """Attach a note to the selected region (→ card's Notes field)."""
        targets = self._expand_to_groups(self._selected)
        if targets:
            self._edit_note(targets)

    def group_summary(self) -> dict:
        """Return {"groups": count_of_distinct_groups, "ungrouped": count}."""
        gids = {b.group for b in self._boxes if b.group is not None}
        ungrouped = sum(1 for b in self._boxes if b.group is None)
        return {"groups": len(gids), "ungrouped": ungrouped}

    # ----------------------------------------------------------- undo / redo

    def _push_undo(self):
        self._undo.append(self.get_boxes())
        if len(self._undo) > _MAX_HISTORY:
            self._undo.pop(0)
        self._redo.clear()
        self._nudging = False

    def _restore(self, state: list[dict]):
        self._boxes = [_Box.from_dict(d) for d in state]
        self._selected = set()
        existing_gids = [b.group for b in self._boxes if b.group is not None]
        if existing_gids:
            self._next_gid = max(max(existing_gids) + 1, self._next_gid)
        self.boxes_changed.emit()
        self.update()

    def undo(self):
        if not self._undo:
            return
        self._redo.append(self.get_boxes())
        self._restore(self._undo.pop())
        self._nudging = False

    def redo(self):
        if not self._redo:
            return
        self._undo.append(self.get_boxes())
        self._restore(self._redo.pop())
        self._nudging = False

    # ----------------------------------------------------------- copy / paste

    def copy_selected(self):
        if self._word_sel:
            QApplication.clipboard().setText(
                slide_text.selected_text(self._word_lines, self._word_sel))
            return
        if self._selected:
            self._clipboard = [b.to_dict() for b in self._selected]

    def paste(self):
        if not self._clipboard:
            return
        self._push_undo()
        # remap clipboard group ids to fresh ones so pasting never merges
        # with an existing group on this slide
        gid_map: dict[int, int] = {}
        guid_map: dict[str, str] = {}
        # offset only if an identical box already sits at the same spot
        # (i.e. pasting onto the slide the boxes were copied from)
        existing = {(d["x"], d["y"], d["w"], d["h"]) for d in self.get_boxes()}
        collide = any(
            (d["x"], d["y"], d["w"], d["h"]) in existing for d in self._clipboard
        )
        off = 14 if collide else 0

        pasted = []
        for d in self._clipboard:
            gid = d.get("group")
            guid = d.get("group_uid")
            if gid is not None:
                if gid not in gid_map:
                    gid_map[gid] = self._next_gid
                    self._next_gid += 1
                gid = gid_map[gid]
                if guid is not None:
                    guid = guid_map.setdefault(guid, uuid.uuid4().hex)
            # fresh box id — a pasted box is a new region, not the old card
            box = _Box(d["x"] + off, d["y"] + off, d["w"], d["h"],
                       gid, guid, d.get("shape", "rect"), d.get("mode"),
                       d.get("note", ""), None, d.get("angle", 0.0))
            self._boxes.append(box)
            pasted.append(box)

        self._selected = set(pasted)
        self.boxes_changed.emit()
        self.update()

    # ---------------------------------------------------------------- private

    @property
    def _disp(self) -> float:
        # Display scale: image pixels → screen. Pages are rendered at
        # _render_scale× resolution for sharpness, so 100% zoom shows the
        # page at its natural size, drawn from the higher-res pixels.
        return self._zoom / self._render_scale

    def _apply_size(self):
        if self._pixmap:
            self.setFixedSize(int(self._orig_w * self._disp),
                              int(self._orig_h * self._disp))

    def _to_img(self, spos: QPoint) -> QPointF:
        return QPointF(spos.x() / self._disp, spos.y() / self._disp)

    def _group_members(self, box: _Box) -> set[_Box]:
        if box.group is None:
            return {box}
        return {b for b in self._boxes if b.group == box.group}

    def _expand_to_groups(self, boxes: set) -> set:
        out: set[_Box] = set()
        for b in boxes:
            out |= self._group_members(b)
        return out

    def _annot_at(self, spos: QPoint) -> Optional[dict]:
        for a in reversed(self._annots):
            if annotation_rect(a, self._disp).contains(spos):
                return a
        return None

    def _band_rect(self) -> Optional[QRect]:
        if not (self._drag_start and self._drag_current):
            return None
        tmp = _Box(self._drag_start.x(), self._drag_start.y(),
                   self._drag_current.x() - self._drag_start.x(),
                   self._drag_current.y() - self._drag_start.y())
        return tmp.screen_rect(self._disp)

    def _apply_band_selection(self):
        """Live-update the selection while the marquee is dragged."""
        band = self._band_rect()
        if band is None:
            return
        hits = {b for b in self._boxes
                if band.intersects(b.bounds_screen(self._disp))}
        self._selected = self._band_base_sel | hits

    def _edit_note(self, targets: set):
        current = next((b.note for b in targets if b.note), "")
        text, ok = QInputDialog.getMultiLineText(
            self, "Note", "Shown under the answer:", current)
        if not ok:
            return
        self._push_undo()
        for b in targets:
            b.note = text.strip()
        self.boxes_changed.emit()
        self.update()

    # ----------------------------------------------------------------- paint

    def _paint_shape(self, p: QPainter, box: _Box, r: QRect,
                     fill: QColor, border: QColor, border_w: float):
        pen = QPen(border, border_w)
        if box.shape == "ellipse":
            p.setPen(pen)
            p.setBrush(fill)
            p.drawEllipse(r)
            p.setBrush(Qt.BrushStyle.NoBrush)
        else:
            p.fillRect(r, fill)
            p.setPen(pen)
            p.drawRect(r)

    def _display_pixmap(self) -> QPixmap:
        """The slide scaled to the current zoom, in the screen's own pixels. Scaling a
        full-resolution slide on every paint (every mouse move while drawing or dragging)
        was most of the cost of a repaint; now it happens once per slide and zoom step."""
        dpr = self.devicePixelRatioF() or 1.0
        w = max(1, round(self._orig_w * self._disp * dpr))
        h = max(1, round(self._orig_h * self._disp * dpr))
        # a counter, not id(): a freed pixmap's id can be reused by the next slide's
        key = (getattr(self, "_pixmap_gen", 0), w, h)
        if getattr(self, "_scaled_key", None) != key:
            self._scaled = self._pixmap.scaled(w, h, Qt.AspectRatioMode.IgnoreAspectRatio,
                                               Qt.TransformationMode.SmoothTransformation)
            self._scaled.setDevicePixelRatio(dpr)
            self._scaled_key = key
        return self._scaled

    def paintEvent(self, _event):
        if not getattr(self, "_bar_sync_queued", False):
            self._bar_sync_queued = True

            def _go():
                self._bar_sync_queued = False
                self._sync_textbar()
            QTimer.singleShot(0, _go)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        if self._pixmap:
            p.fillRect(_event.rect(), QColor(255, 255, 255))
            p.drawPixmap(0, 0, self._display_pixmap())

        # Text written onto the slide. Painted before the boxes, because it
        # is part of the picture: a mask drawn over one has to cover it.
        editing_id = (self._editing[1]
                      if (self._editing and self._editing[0] == "annot")
                      else None)
        for a in self._annots:
            r = annotation_rect(a, self._disp)
            if a["id"] != editing_id:
                draw_annotation(p, a, r, self._disp)
            if self._tool == "text":
                # only while the tool is up, so they read as slide content
                # the rest of the time
                sel = a["id"] == self._annot_sel
                pen = QPen(_ANNOT_HINT, 2 if sel else 1)
                pen.setStyle(Qt.PenStyle.SolidLine if sel
                             else Qt.PenStyle.DashLine)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(r)
                if sel:
                    p.setBrush(QColor(255, 255, 255))
                    p.setPen(QPen(_ANNOT_HINT, 1))
                    for pt in (r.topLeft(), r.topRight(),
                               r.bottomLeft(), r.bottomRight()):
                        p.drawRect(QRect(pt.x() - _HANDLE_SIZE,
                                         pt.y() - _HANDLE_SIZE,
                                         _HANDLE_SIZE * 2, _HANDLE_SIZE * 2))
                    p.setBrush(Qt.BrushStyle.NoBrush)
            elif self._annot_press is not None and self._annot_press[0] is a:
                # grabbed in Select: outline it so you can see where it is going
                p.setPen(QPen(_ANNOT_HINT, 2))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(r)

        font = p.font()
        font.setPointSize(8)
        font.setBold(True)
        p.setFont(font)

        for box in self._boxes:
            sel = box in self._selected
            r = box.screen_rect(self._disp)

            # Everything below draws the box unrotated; the painter is
            # turned about the box's centre instead, so labels, badges and
            # handles all follow it for free.
            turned = bool(box.angle)
            if turned:
                p.save()
                c = box.centre()
                p.translate(c.x() * self._disp, c.y() * self._disp)
                p.rotate(box.angle)
                p.translate(-c.x() * self._disp, -c.y() * self._disp)

            if box.group is not None:
                fill = _group_color(box.group, sel, alpha=self._fill_alpha())
                border = (_SEL_BORDER if sel
                          else _group_color(box.group, sel, alpha=230))
            else:
                fill = self._sel_fill if sel else self._ungrouped_fill
                border = _SEL_BORDER if sel else self._ungrouped_border

            self._paint_shape(p, box, r, fill, border, 2.5 if sel else 1.5)

            # the label written across the mask — drawn the way the card
            # draws it, so the canvas is showing the real thing
            if box.label and label_fits(box.norm().w, box.norm().h,
                                        self._orig_h):
                lf = QFont(p.font())
                lf.setBold(True)
                lf.setPixelSize(max(6, int(label_font_size(self._orig_h)
                                           * self._disp)))
                p.setFont(lf)
                p.setPen(QColor(255, 255, 255))
                p.drawText(r, Qt.AlignmentFlag.AlignCenter, box.label)
                p.setFont(font)

            # mode-override badge (bottom-left) — only when this region
            # deviates from the slide/PDF default
            if box.mode is not None and r.height() >= 16 and r.width() >= 26:
                label = _MODE_LABELS.get(box.mode, "")
                if label:
                    chip = QRect(r.left() + 2, r.bottom() - 13, 20, 11)
                    p.fillRect(chip, _BADGE_BG)
                    p.setPen(_BADGE_FG)
                    p.drawText(chip, Qt.AlignmentFlag.AlignCenter, label)

            # note indicator (top-right dot)
            if box.note:
                d = 7
                dot = QRect(r.right() - d - 2, r.top() + 2, d, d)
                p.setPen(QPen(QColor(60, 60, 60, 220), 1))
                p.setBrush(QColor(255, 255, 255, 235))
                p.drawEllipse(dot)
                p.setBrush(Qt.BrushStyle.NoBrush)

            # corner resize handles — only on selected boxes to keep the
            # canvas uncluttered. Filled with the box's border colour and
            # outlined white so they read as handles on both the mask and
            # the page background.
            if sel:
                hfill = QColor(border)
                hfill.setAlpha(255)
                p.setPen(QPen(_HANDLE_OUTLINE, 1))
                for h in _local_handles(r):
                    p.fillRect(h, hfill)
                    p.drawRect(h)
                # the rotate knob, Select tool only (under Draw that spot
                # starts the next box)
                if self._tool == "select":
                    top = QPoint(r.center().x(), r.top())
                    knob = QPoint(top.x(), top.y() - _KNOB_STALK)
                    p.setPen(QPen(hfill, 1.5))
                    p.drawLine(top, knob)
                    p.setPen(QPen(_HANDLE_OUTLINE, 1.5))
                    p.setBrush(hfill)
                    p.drawEllipse(knob, _KNOB_R, _KNOB_R)
                    p.setBrush(Qt.BrushStyle.NoBrush)

            if turned:
                p.restore()

        # in-progress draw
        if self._drawing and self._drag_start and self._drag_current:
            tmp = _Box(self._drag_start.x(), self._drag_start.y(),
                       self._drag_current.x() - self._drag_start.x(),
                       self._drag_current.y() - self._drag_start.y())
            r = tmp.screen_rect(self._disp)
            self._paint_shape(p, tmp, r, self._ungrouped_fill,
                              self._ungrouped_border, 1.5)

        # the text box being dragged out
        if self._texting:
            band = self._band_rect()
            if band is not None:
                p.fillRect(band, _ANNOT_BG)
                pen = QPen(_ANNOT_HINT, 1)
                pen.setStyle(Qt.PenStyle.DashLine)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(band)

        p.setPen(QPen(_WORD_LINE, 1))
        p.setBrush(_WORD_SEL)
        for x0, y0, x1, y1 in slide_text.highlight(self._word_lines, self._word_sel):
            p.drawRect(QRectF(x0 * self._disp, y0 * self._disp,
                              (x1 - x0) * self._disp, (y1 - y0) * self._disp))

        # what each crop's cards will show, outlined as it was dragged
        pen = QPen(_SCAN_BORDER, 2)
        pen.setStyle(Qt.PenStyle.DashLine)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for c in self._crops:
            p.setPen(pen)
            p.drawRect(QRectF(c["x"] * self._disp, c["y"] * self._disp,
                              c["w"] * self._disp, c["h"] * self._disp))

        # the region being dragged out for Detect or a crop: everything outside it is
        # dimmed, so what is about to be scanned is unmistakable
        if self._scanning:
            band = self._band_rect()
            if band is not None:
                whole = self.rect()
                for part in (QRect(whole.left(), whole.top(),
                                   whole.width(), band.top() - whole.top()),
                             QRect(whole.left(), band.bottom() + 1,
                                   whole.width(), whole.bottom() - band.bottom()),
                             QRect(whole.left(), band.top(),
                                   band.left() - whole.left(), band.height()),
                             QRect(band.right() + 1, band.top(),
                                   whole.right() - band.right(), band.height())):
                    if part.width() > 0 and part.height() > 0:
                        p.fillRect(part, _SCAN_SHADE)
                pen = QPen(_SCAN_BORDER, 2)
                pen.setStyle(Qt.PenStyle.DashLine)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(band)

        # rubber-band marquee (select tool)
        if self._banding:
            band = self._band_rect()
            if band is not None:
                p.fillRect(band, _BAND_FILL)
                pen = QPen(_BAND_BORDER, 1)
                pen.setStyle(Qt.PenStyle.DashLine)
                p.setPen(pen)
                p.drawRect(band)

        p.end()

    # ------------------------------------------------------------- gestures

    def event(self, ev):
        # macOS trackpad pinch arrives as a native gesture, not a wheel event
        if ev.type() == QEvent.Type.NativeGesture:
            try:
                if ev.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                    self.zoom_gesture.emit(ev.value(), ev.position().toPoint())
                    return True
            except AttributeError:
                pass
        return super().event(ev)

    def wheelEvent(self, ev):
        # Ctrl/Cmd + scroll zooms (mouse-wheel equivalent of the pinch);
        # a plain scroll is left for the scroll area to pan with.
        if ev.modifiers() & (Qt.KeyboardModifier.ControlModifier
                             | Qt.KeyboardModifier.MetaModifier):
            delta = ev.angleDelta().y() / 800.0
            if delta:
                self.zoom_gesture.emit(delta, ev.position().toPoint())
            ev.accept()
        else:
            ev.ignore()

    # --------------------------------------------------------------- mouse

    def _handle_at(self, spos: QPoint):
        """Return (box, corner) if spos hits a corner handle of a selected box."""
        for box in reversed(self._boxes):
            if box not in self._selected:
                continue
            for corner, rect in box.corner_handles(self._disp).items():
                if rect.contains(spos):
                    return box, corner
        return None, None

    def _edge_at(self, spos: QPoint):
        """Return (box, edge) if spos is on an edge of a selected box."""
        outside = self._tool == "select"
        for box in reversed(self._boxes):
            if box not in self._selected:
                continue
            edge = box.edge_at(spos.x(), spos.y(), self._disp, outside)
            if edge:
                return box, edge
        return None, None

    def _rotate_at(self, spos: QPoint):
        """Return (box, corner) if spos is in a selected box's rotate ring.

        Select tool only. The ring sits on empty slide just outside a corner,
        which under the Draw tool is where you press to start the next box —
        drawing has to win there.
        """
        if self._tool != "select":
            return None, None
        for box in reversed(self._boxes):
            if box in self._selected and box.knob_at(spos.x(), spos.y(), self._disp):
                return box, "knob"
        for box in reversed(self._boxes):
            if box not in self._selected:
                continue
            corner = box.rotate_corner_at(spos.x(), spos.y(), self._disp)
            if corner:
                return box, corner
        return None, None

    def _begin_resize(self, box: _Box, handle: str):
        """Start a corner (two-axis) or edge (one-axis) resize.

        The corner opposite the handle is pinned in slide coordinates and the
        drag is measured in the box's own frame, so the maths is identical
        whether the box is rotated or not — and an edge drag is just a corner
        drag with one axis held at its current extent.
        """
        anchor_name, free = _RESIZE_HANDLES[handle]
        n = box.norm()
        sx = 1.0 if anchor_name in ("tl", "bl") else -1.0
        sy = 1.0 if anchor_name in ("tl", "tr") else -1.0
        self._pre_drag = self.get_boxes()
        self._resizing = box
        self._resize_free = free
        self._resize_angle = box.angle
        self._resize_anchor = box.to_world(box.local_corner(anchor_name))
        self._resize_fixed = (sx * n.w, sy * n.h)

    def _begin_rotate(self, box: _Box, ipos: QPointF):
        """Start a rotation drag around the selection's centre."""
        targets = (set(self._selected)
                   if box in self._selected and len(self._selected) > 1
                   else {box})
        xs: list[float] = []
        ys: list[float] = []
        for b in targets:
            n = b.norm()            # settle any inverted rect before turning it
            b.x, b.y, b.w, b.h = n.x, n.y, n.w, n.h
            for name in ("tl", "tr", "bl", "br"):
                w = b.to_world(b.local_corner(name))
                xs.append(w.x())
                ys.append(w.y())
        pivot = QPointF((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0)
        self._pre_drag = self.get_boxes()
        self._rot_pivot = pivot
        self._rot_start = math.degrees(math.atan2(ipos.y() - pivot.y(),
                                                  ipos.x() - pivot.x()))
        self._rotating = [(b, b.centre(), b.angle) for b in targets]

    def _apply_rotate(self, ipos: QPointF, shift: bool):
        pivot = self._rot_pivot
        assert pivot is not None and self._rotating is not None
        delta = math.degrees(math.atan2(ipos.y() - pivot.y(),
                                        ipos.x() - pivot.x())) - self._rot_start
        if shift:
            if len(self._rotating) == 1:
                a0 = self._rotating[0][2]
                delta = round((a0 + delta) / _ROT_SNAP) * _ROT_SNAP - a0
            else:
                delta = round(delta / _ROT_SNAP) * _ROT_SNAP
        for box, centre0, angle0 in self._rotating:
            box.angle = (angle0 + delta) % 360.0
            if len(self._rotating) > 1:
                c = pivot + _rot_vec(centre0 - pivot, delta)
                box.x = c.x() - box.w / 2.0
                box.y = c.y() - box.h / 2.0

    def mousePressEvent(self, event):
        self.setFocus()

        if event.button() == Qt.MouseButton.RightButton:
            self._context_menu(event.pos())
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return

        spos = event.pos()
        ipos = self._to_img(spos)
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)

        if self._scan_armed:
            self._scanning = True
            self._drag_start = ipos
            self._drag_current = ipos
            self.update()
            return

        if self._tool == "words":
            self._words_press(spos)
            return

        if self._tool == "text":
            self._commit_edit()
            # a corner of the selected text box — resize
            a, corner = self._annot_handle_at(spos)
            if a is not None:
                self._annot_resize = (a, corner)
                self._pre_annots = [dict(x) for x in self._annots]
                return
            # inside a text box — move it, or edit it if the mouse never moves
            hit = self._annot_at(spos)
            if hit is not None:
                self._annot_sel = hit["id"]
                self._annot_press = [hit, ipos, False]
                self._pre_annots = [dict(x) for x in self._annots]
                self.update()
                return
            # an occlusion box — label its mask
            for box in reversed(self._boxes):
                if box.contains_screen(spos.x(), spos.y(), self._disp):
                    if label_fits(box.norm().w, box.norm().h, self._orig_h):
                        self._annot_sel = None
                        self._begin_edit("label", box.id)
                    else:
                        self.label_activated.emit(box.id)
                    return
            self._annot_sel = None
            self._texting = True
            self._drag_start = ipos
            self._drag_current = ipos
            self.update()
            return

        self._press_spos = spos
        self._drag_started = False
        self._shift_press_box = None

        # corner handle of a selected box?
        box, corner = self._handle_at(spos)
        if box is not None:
            self._begin_resize(box, corner)
            self.update()
            return

        # edge of a selected box — one-axis resize, no handle drawn for it
        box, edge = self._edge_at(spos)
        if box is not None:
            self._begin_resize(box, edge)
            self.update()
            return

        # just outside a corner — rotate
        box, corner = self._rotate_at(spos)
        if box is not None:
            self._begin_rotate(box, ipos)
            self.update()
            return

        # a text box (drawn on top of the boxes) can be dragged in Select too;
        # editing its words stays with the Text tool
        if self._tool == "select" and not shift:
            hit = self._annot_at(spos)
            if hit is not None:
                self._selected = set()
                self._annot_press = [hit, ipos, False]
                self._pre_annots = [dict(x) for x in self._annots]
                self.update()
                return

        # click inside a box?
        for box in reversed(self._boxes):
            if box.contains_screen(spos.x(), spos.y(), self._disp):
                if shift:
                    # Defer: a shift-CLICK toggles selection membership, a
                    # shift-DRAG moves the box's whole group. Which one it
                    # is only becomes clear once the mouse moves (or not).
                    self._shift_press_box = box
                else:
                    if box not in self._selected:
                        self._selected = {box}
                    # if already selected, allow move without deselecting others
                self._pre_drag = self.get_boxes()
                self._moving = box
                n = box.norm()
                self._move_offset = ipos - QPointF(n.x, n.y)
                self.update()
                return

        # empty space — marquee-select or draw, depending on the active tool
        if self._tool == "select":
            self._banding = True
            self._band_base_sel = set(self._selected) if shift else set()
            if not shift:
                self._selected = set()
        else:
            if not shift:
                self._selected = set()
            self._drawing = True
            self._draw_shift = shift
        self._drag_start = ipos
        self._drag_current = ipos
        self.update()

    def mouseMoveEvent(self, event):
        if self._annot_resize is not None:
            a, corner = self._annot_resize
            ip = self._to_img(event.pos())
            x0, y0 = a["x"], a["y"]
            x1, y1 = a["x"] + a["w"], a["y"] + a["h"]
            if "l" in corner: x0 = ip.x()
            else:             x1 = ip.x()
            if "t" in corner: y0 = ip.y()
            else:             y1 = ip.y()
            a["x"], a["y"] = int(min(x0, x1)), int(min(y0, y1))
            a["w"], a["h"] = max(12, int(abs(x1 - x0))), max(10, int(abs(y1 - y0)))
            if a.get("size"):
                a["auto"] = False      # dragged to a width: wrap inside it
                if "t" in corner:
                    bottom = y1
                    layout_annotation(a, self.font())
                    a["y"] = int(bottom - a["h"])
                else:
                    a["y"] = int(y0)
                    layout_annotation(a, self.font())
            self._sync_textbar()
            self.update()
            return
        if self._annot_press is not None:
            a, start, moved = self._annot_press
            ip = self._to_img(event.pos())
            if not moved and (abs(ip.x() - start.x()) > 3
                              or abs(ip.y() - start.y()) > 3):
                self._annot_press[2] = moved = True
                self._annot_move = a
            if moved:
                a["x"] = int(a["x"] + ip.x() - start.x())
                a["y"] = int(a["y"] + ip.y() - start.y())
                self._annot_press[1] = ip
                self.update()
            return
        if self._texting:
            self._drag_current = self._to_img(event.pos())
            self.update()
            return
        if self._scanning:
            self._drag_current = self._to_img(event.pos())
            self.update()
            return
        spos = event.pos()
        ipos = self._to_img(spos)
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)

        if self._rotating:
            self._apply_rotate(ipos, shift)
            self.update()
            return

        if self._resizing:
            box = self._resizing
            a = self._resize_anchor
            v = _rot_vec(ipos - a, -self._resize_angle)
            fx, fy = self._resize_fixed
            vx = v.x() if "x" in self._resize_free else fx
            vy = v.y() if "y" in self._resize_free else fy
            # put the new centre where it has to be for the anchor to hold
            c = a + _rot_vec(QPointF(vx / 2.0, vy / 2.0), self._resize_angle)
            box.x = c.x() - vx / 2.0
            box.y = c.y() - vy / 2.0
            box.w = vx
            box.h = vy
            self.update()
            return

        if self._moving:
            if not self._drag_started:
                if (spos - (self._press_spos or spos)).manhattanLength() < _DRAG_THRESHOLD:
                    return
                self._drag_started = True
                if self._shift_press_box is not None:
                    # shift-drag → move the whole group together
                    self._selected = self._group_members(self._shift_press_box)
            delta = ipos - self._move_offset
            # Move all selected boxes together if the dragged box is selected
            if self._moving in self._selected and len(self._selected) > 1:
                n = self._moving.norm()
                dx = delta.x() - n.x
                dy = delta.y() - n.y
                for b in self._selected:
                    bn = b.norm()
                    b.x = bn.x + dx
                    b.y = bn.y + dy
                    b.w = bn.w; b.h = bn.h
                # update offset so next frame delta is correct
                self._move_offset = ipos - QPointF(
                    self._moving.norm().x, self._moving.norm().y
                )
            else:
                self._moving.x = delta.x()
                self._moving.y = delta.y()
            self.update()
            return

        if self._drawing or self._banding:
            self._drag_current = ipos
            if self._banding:
                self._apply_band_selection()
            self.update()
            return

        if self._tool == "text":
            a, corner = self._annot_handle_at(spos)
            if a is not None:
                self.setCursor(_dir_cursor(_HANDLE_DIR[corner]))
            elif self._annot_at(spos) is not None:
                self.setCursor(QCursor(Qt.CursorShape.SizeAllCursor))
            else:
                self._update_cursor()
            return

        if self._tool == "words" and not self._scan_armed:
            if event.buttons() & Qt.MouseButton.LeftButton:
                self._words_move(event)
            else:
                self._words_hover(event.pos())
            return

        # while armed for Detect there is nothing to hover: no handles, no
        # boxes to grab, just the region waiting to be dragged out
        if self._scan_armed:
            self._update_cursor()
            return

        if self._tool == "select" and self._annot_at(spos) is not None \
                and self._handle_at(spos)[0] is None and self._edge_at(spos)[0] is None \
                and self._rotate_at(spos)[0] is None:
            self.setCursor(QCursor(Qt.CursorShape.SizeAllCursor))
            return

        # cursor hints — edge resize and rotation are hover-only, so the
        # cursor is the only thing that announces them
        box, corner = self._handle_at(spos)
        if box is not None:
            self.setCursor(_dir_cursor(_HANDLE_DIR[corner] + box.angle))
            return
        box, edge = self._edge_at(spos)
        if box is not None:
            self.setCursor(_dir_cursor(_HANDLE_DIR[edge] + box.angle))
            return
        box, corner = self._rotate_at(spos)
        if box is not None:
            self.setCursor(_rotate_cursor())
            return
        for box in reversed(self._boxes):
            if box.contains_screen(spos.x(), spos.y(), self._disp):
                self.setCursor(QCursor(Qt.CursorShape.SizeAllCursor))
                return
        self._update_cursor()

    def _commit_drag(self):
        """Push the pre-drag snapshot onto undo, unless nothing changed."""
        if self._pre_drag is not None and self._pre_drag != self.get_boxes():
            self._undo.append(self._pre_drag)
            if len(self._undo) > _MAX_HISTORY:
                self._undo.pop(0)
            self._redo.clear()
            self._nudging = False
        self._pre_drag = None

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return

        if self._tool == "words" and not self._scanning:
            self._words_release(event.pos())
            return

        if self._rotating:
            self._rotating = None
            self._rot_pivot = None
            self._commit_drag()
            self.boxes_changed.emit()
            self.update()
            return

        if self._resizing:
            # normalize in place so future anchor math starts clean
            n = self._resizing.norm()
            self._resizing.x, self._resizing.y = n.x, n.y
            self._resizing.w, self._resizing.h = n.w, n.h
            self._resizing = None
            self._resize_anchor = None
            self._commit_drag()
            self.boxes_changed.emit()
            return

        if self._moving:
            if not self._drag_started and self._shift_press_box is not None:
                # plain shift-click: toggle selection membership
                box = self._shift_press_box
                if box in self._selected:
                    self._selected.discard(box)
                else:
                    self._selected.add(box)
            self._moving = None
            self._shift_press_box = None
            self._commit_drag()
            self.boxes_changed.emit()
            self.update()
            return

        if self._annot_resize is not None:
            self._annot_resize = None
            self._commit_annots()
            return
        if self._annot_press is not None:
            a, _, moved = self._annot_press
            self._annot_press = None
            self._annot_move = None
            if moved:
                self._commit_annots()
            else:
                # a click (no drag) types into it, in Select as in Text
                self._begin_edit("annot", a["id"])
            return

        if self._texting:
            start, cur = self._drag_start, self._drag_current
            self._texting = False
            self._drag_start = None
            self._drag_current = None
            self.update()
            if start is None or cur is None:
                return
            x, y = min(start.x(), cur.x()), min(start.y(), cur.y())
            w = abs(cur.x() - start.x())
            size = self._default_text_size()
            # a click starts a box that grows as you type; a drag sets the
            # width it wraps at. Size, weight and colour live in the format bar.
            auto = w < 24 / max(self._disp, 0.01)
            a = {"id": uuid.uuid4().hex, "x": int(x),
                 "y": int(y - (size * 0.7 if auto else 0)),
                 "w": int(w), "h": 0, "text": "", "size": size,
                 "auto": auto, "bold": False, "color": ANNOT_COLORS[0], "bg": True}
            layout_annotation(a, self.font())
            self._annots.append(a)
            self._annot_sel = a["id"]
            self.annotations_changed.emit()
            # straight into typing — that is the whole point of dragging
            # one out, and an empty one removes itself if you type nothing
            self._begin_edit("annot", a["id"])
            return

        if self._scanning:
            start, cur = self._drag_start, self._drag_current
            self._scanning = False
            self._scan_armed = False
            cropping, self._crop_armed = self._crop_armed, False
            self._drag_start = None
            self._drag_current = None
            self._update_cursor()
            self.update()
            if start is None or cur is None:
                self.scan_cancelled.emit()
                return
            x, y = min(start.x(), cur.x()), min(start.y(), cur.y())
            w, h = abs(cur.x() - start.x()), abs(cur.y() - start.y())
            # a click rather than a drag says nothing about where to look
            if w < 8 or h < 8:
                self.scan_cancelled.emit()
                return
            if cropping:
                r = crop_rect({"x": x, "y": y, "w": w, "h": h},
                              self._orig_w, self._orig_h)
                if r:
                    self._crops.append(dict(zip("xywh", r)))
                    self.crops_changed.emit()
                return
            self.scan_region.emit(x, y, w, h)
            return

        if self._banding:
            self._apply_band_selection()
            self._banding = False
            self._band_base_sel = set()
            self._drag_start = None
            self._drag_current = None
            self.update()
            return

        if self._drawing and self._drag_start and self._drag_current:
            tmp = _Box(self._drag_start.x(), self._drag_start.y(),
                       self._drag_current.x() - self._drag_start.x(),
                       self._drag_current.y() - self._drag_start.y())
            n = tmp.norm()
            if n.w > 5 and n.h > 5:
                self._push_undo()
                new_box = _Box(n.x, n.y, n.w, n.h)
                self._boxes.append(new_box)
                # Shift-draw: the new box joins the selection's group so a
                # multi-part card can be sketched in one pass — draw, then
                # keep Shift held while drawing the rest.
                if self._draw_shift and self._selected:
                    grouped = [b for b in self._selected if b.group is not None]
                    if grouped:
                        new_box.group = grouped[0].group
                        new_box.group_uid = grouped[0].group_uid
                    else:
                        gid = self._next_gid
                        self._next_gid += 1
                        guid = uuid.uuid4().hex
                        for b in self._selected:
                            b.group = gid
                            b.group_uid = guid
                        new_box.group = gid
                        new_box.group_uid = guid
                    self._selected = set(self._selected) | {new_box}
                else:
                    self._selected = {new_box}
                self.boxes_changed.emit()
            self._drawing = False
            self._draw_shift = False
            self._drag_start = None
            self._drag_current = None
            self.update()

    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self._tool == "words":
            return
        spos = event.pos()
        for box in reversed(self._boxes):
            if box.contains_screen(spos.x(), spos.y(), self._disp):
                targets = self._group_members(box)
                self._selected = set(targets)
                self.update()
                self._edit_note(targets)
                return

    # --------------------------------------------------------------- keyboard

    def _nudge(self, dx: int, dy: int):
        if not self._selected:
            return
        # coalesce a run of nudges into a single undo step
        if not self._nudging:
            self._push_undo()
            self._nudging = True
        for b in self._selected:
            n = b.norm()
            b.x, b.y, b.w, b.h = n.x + dx, n.y + dy, n.w, n.h
        self.boxes_changed.emit()
        self.update()

    def handle_arrow(self, key, shift: bool = False):
        """Arrow key: nudge the selection, or flip slides when nothing is selected.

        Public because the dialog also binds Left/Right window-level — the
        canvas only receives key events while it holds focus, and slide
        navigation is the one thing you do before ever clicking the slide.
        """
        if self._selected:
            step = _NUDGE_STEP_BIG if shift else _NUDGE_STEP
            dx = {Qt.Key.Key_Left: -step, Qt.Key.Key_Right: step}.get(key, 0)
            dy = {Qt.Key.Key_Up: -step, Qt.Key.Key_Down: step}.get(key, 0)
            self._nudge(dx, dy)
        elif key == Qt.Key.Key_Left:
            self.slide_nav.emit(-1)
        elif key == Qt.Key.Key_Right:
            self.slide_nav.emit(+1)

    def keyPressEvent(self, event: QKeyEvent):
        key = event.key()
        ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)

        if ctrl and key == Qt.Key.Key_Z:
            self.redo() if shift else self.undo()
            return
        if ctrl and key == Qt.Key.Key_Y:
            self.redo()
            return
        if ctrl and shift and key == Qt.Key.Key_C and self._word_sel:
            self.words_cloze.emit()
            return
        if ctrl and key == Qt.Key.Key_C:
            self.copy_selected()
            return
        if ctrl and key == Qt.Key.Key_V:
            self.paste()
            return
        if ctrl and key == Qt.Key.Key_A:
            self.select_all()
            return

        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.handle_arrow(key, shift)
            return

        if (key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)
                and self._tool == "text" and self._annot_sel):
            self._delete_annot()
            return

        if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            if self._selected:
                self._delete_selected()
                return

        if key == Qt.Key.Key_G and self._selected:
            self.group_selected()
            return

        if key == Qt.Key.Key_U and self._selected:
            self.ungroup_selected()
            return

        if key == Qt.Key.Key_N and self._selected:
            self.edit_note_selected()
            return

        if key == Qt.Key.Key_Escape:
            if self._annot_sel:
                self._annot_sel = None
                self.update()
                return
            if self._scan_armed:
                self._cancel_scan()
                return
            if self._word_sel:
                self.clear_words()
                return
            if self._selected:
                self._selected = set()
                self.update()
                return

        super().keyPressEvent(event)

    # --------------------------------------------------------------- context

    def _context_menu(self, spos: QPoint):
        # find clicked box
        clicked = None
        for box in reversed(self._boxes):
            if box.contains_screen(spos.x(), spos.y(), self._disp):
                clicked = box
                break

        menu = QMenu(self)

        if clicked is not None:
            # select the clicked box if not already selected
            if clicked not in self._selected:
                self._selected = {clicked}
                self.update()

            note_act = QAction(
                "Edit Note  (N)" if any(b.note for b in self._selected)
                else "Add Note  (N)", menu)
            note_act.triggered.connect(self.edit_note_selected)
            menu.addAction(note_act)

            # per-region occlusion-mode override
            mode_menu = menu.addMenu("Occlusion Mode")
            region = self._expand_to_groups(self._selected)
            current_modes = {b.mode for b in region}
            for label, value in (
                ("Slide Default", None),
                ("Hide All, Show One", "ao"),
                ("Hide One, Show One", "oa"),
            ):
                act = QAction(label, mode_menu)
                act.setCheckable(True)
                act.setChecked(current_modes == {value})
                act.triggered.connect(
                    lambda _, m=value: self.set_mode_selected(m))
                mode_menu.addAction(act)

            if any(b.angle for b in self._selected):
                straighten = QAction("Reset Rotation", menu)
                straighten.triggered.connect(self.reset_rotation_selected)
                menu.addAction(straighten)

            menu.addSeparator()

            copy_act = QAction("Copy  (Ctrl+C)", menu)
            copy_act.triggered.connect(self.copy_selected)
            menu.addAction(copy_act)

            remove_act = QAction(
                f"Remove Box{'es' if len(self._selected) > 1 else ''}  (Del)", menu
            )
            remove_act.triggered.connect(self._delete_selected)
            menu.addAction(remove_act)

            menu.addSeparator()

            group_act = QAction("Group Selected  (G)", menu)
            group_act.setEnabled(len(self._selected) >= 2)
            group_act.triggered.connect(self.group_selected)
            menu.addAction(group_act)

            ungroup_act = QAction("Ungroup Selected  (U)", menu)
            ungroup_act.setEnabled(any(b.group is not None for b in self._selected))
            ungroup_act.triggered.connect(self.ungroup_selected)
            menu.addAction(ungroup_act)

            # "select whole group" if clicked box is grouped
            if clicked.group is not None:
                sel_grp = QAction(f"Select All in Group {clicked.group + 1}", menu)
                sel_grp.triggered.connect(
                    lambda _, gid=clicked.group: self._select_group(gid)
                )
                menu.addSeparator()
                menu.addAction(sel_grp)
        else:
            sel_all_act = QAction("Select All  (Ctrl+A)", menu)
            sel_all_act.setEnabled(bool(self._boxes))
            sel_all_act.triggered.connect(self.select_all)
            menu.addAction(sel_all_act)

            paste_act = QAction("Paste  (Ctrl+V)", menu)
            paste_act.setEnabled(bool(self._clipboard))
            paste_act.triggered.connect(self.paste)
            menu.addAction(paste_act)

            menu.addSeparator()
            crop_act = QAction("Crop Cards to Area", menu)
            crop_act.triggered.connect(self.arm_crop)
            menu.addAction(crop_act)
            crop = self._crop_at(spos)
            if crop is not None:
                uncrop_act = QAction("Remove Crop", menu)
                uncrop_act.triggered.connect(lambda _: self._remove_crop(crop))
                menu.addAction(uncrop_act)

        menu.exec(self.mapToGlobal(spos))

    def _delete_selected(self):
        if not self._selected:
            return
        self._push_undo()
        for b in list(self._selected):
            if b in self._boxes:
                self._boxes.remove(b)
        self._selected = set()
        self.boxes_changed.emit()
        self.update()

    def _select_group(self, gid: int):
        self._selected = {b for b in self._boxes if b.group == gid}
        self.update()
