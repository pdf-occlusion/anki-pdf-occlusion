"""Auto-occlude: a first draft of a lecture's boxes, placed by the server.

The add-on does the slide work here: it reads each slide's words (the PDF's
text layer, plus text recognition on the picture for figure labels), sends
the slide images and their words to the PDF Occlusion server in small
batches, and turns the plan that comes back into ordinary boxes on the
canvas. Nothing is saved until the student presses Create All Cards.

The server holds the model key and counts lecture credits; this file only
ever holds the student's own sign-in key, in user_files/account.json.
"""
import base64
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import webbrowser
from typing import Optional

from aqt import mw
from aqt.qt import (
    QAbstractButton, QApplication, QBuffer, QButtonGroup, QCheckBox, QColor, QComboBox, QFont, QFontMetrics,
    QFrame, QHBoxLayout, QIcon, QImage, QIODevice, QLabel, QMenu, QPainter, QPainterPath, QPen, QPixmap,
    QPlainTextEdit, QPointF, QProgressDialog, QPushButton, QRect, QRectF, QScrollArea, QSize, QSizePolicy,
    QSpinBox, QTimer, QToolButton, QVBoxLayout, QWidget, Qt, pyqtSignal,
)
from aqt.utils import showWarning, tooltip

from . import ocr
from . import telemetry
from .version import VERSION

DEFAULT_SERVER = "https://pdf-occlusion-api.pdf-occlusion.workers.dev"
SITE = "https://pdf-occlusion.com"
ANKIWEB_PAGE = "https://ankiweb.net/shared/info/783821131"
MAX_PIXELS = 1_150_000
_ACCOUNT = os.path.join(os.path.dirname(__file__), "user_files", "account.json")

# The few choices that apply to any document; the server works out the rest
# (what kind of document it is, what matters on each page) by reading it.
# (setting, label, [(value, label), ...]); the first choice is the default
DENSITY = ("density", "Cards", [
    ("fewer", "Fewer"),
    ("balanced", "Balanced"),
    ("more", "More"),
])
MORE = [
    ("labels", "Figure Labels", [
        ("auto", "Decide for Each Document"),
        ("key", "Only the Ones That Matter"),
        ("all", "Every Label"),
    ]),
    ("text", "Bullet Text", [
        ("key_phrase", "Hide the Key Phrase"),
        ("whole_point", "Hide the Whole Point"),
    ]),
    ("tables", "Tables", [
        ("per_cell", "One Card per Cell"),
        ("per_row", "One Card per Row"),
    ]),
]
DEFAULTS = {
    "density": "balanced",
    **{key: opts[0][0] for key, _, opts in MORE},
    "skip_admin": True, "custom": "", "use_notes": True, "scope": "empty",
    "make": "occlusion", "quiz_style": "step1", "quiz_count": 20, "card_style": "complete",
    "show_more": False,
}
# what the server gets with every batch
SENT = ["density", "labels", "text", "tables", "skip_admin", "custom"]


# ------------------------------------------------------------------ config

def _cfg() -> dict:
    return mw.addonManager.getConfig(__name__.split(".")[0]) or {}


def settings() -> dict:
    s = dict(DEFAULTS)
    saved = _cfg().get("auto_occlude") or {}
    if "skip_admin" not in saved:
        # saved by a version with the old, longer list of choices: keep only
        # what still means the same thing
        saved = {k: v for k, v in saved.items() if k in ("custom", "use_notes", "scope")}
    s.update({k: v for k, v in saved.items() if k in DEFAULTS})
    return s


def save_settings(s: dict) -> None:
    pkg = __name__.split(".")[0]
    cfg = mw.addonManager.getConfig(pkg) or {}
    cfg["auto_occlude"] = {k: s[k] for k in DEFAULTS}
    mw.addonManager.writeConfig(pkg, cfg)


# Seconds each step of a run usually takes, so the progress bar can move steadily
# while the server works. Starting guesses come from test runs; each finished run
# nudges them toward what this computer actually saw.
TIMING_DEFAULTS = {"prep_slide": 0.15, "start": 15.0, "batch_base": 6.0,
                   "box_slide": 4.0, "card_slide": 9.0, "quiz_question": 4.0}


def timing() -> dict:
    t = dict(TIMING_DEFAULTS)
    saved = _cfg().get("auto_timing") or {}
    t.update({k: float(v) for k, v in saved.items() if k in t and isinstance(v, (int, float)) and v > 0})
    return t


def learn_timing(key: str, seconds: float) -> None:
    """Move one remembered step time a third of the way toward what was just measured."""
    pkg = __name__.split(".")[0]
    cfg = mw.addonManager.getConfig(pkg) or {}
    t = timing()
    t[key] = round(min(max(t[key] + (seconds - t[key]) / 3, 0.5), 600), 2)
    cfg["auto_timing"] = t
    mw.addonManager.writeConfig(pkg, cfg)


def server() -> str:
    return (_cfg().get("auto_occlude_server") or DEFAULT_SERVER).rstrip("/")


def account() -> dict:
    try:
        with open(_ACCOUNT, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_account(a: dict) -> None:
    os.makedirs(os.path.dirname(_ACCOUNT), exist_ok=True)
    tmp = _ACCOUNT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(a, f)
    os.replace(tmp, _ACCOUNT)


def sign_out() -> None:
    try:
        os.remove(_ACCOUNT)
    except OSError:
        pass


# ------------------------------------------------------------------ server

class ServerError(Exception):
    def __init__(self, status: int, message: str, data: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.data = data or {}


@functools.lru_cache(maxsize=1)
def device_id() -> str:
    """A one-way hash of this computer's hardware id. The server counts free
    pages per computer with it; the id itself never leaves this machine."""
    raw = ""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                                 capture_output=True, text=True, timeout=5).stdout
            m = re.search(r'"IOPlatformUUID" = "([^"]+)"', out)
            raw = m.group(1) if m else ""
        elif sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                raw = str(winreg.QueryValueEx(k, "MachineGuid")[0])
        else:
            for p in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
                try:
                    with open(p) as f:
                        raw = f.read().strip()
                except OSError:
                    continue
                if raw:
                    break
    except Exception:       # noqa: BLE001 - fall back to the network card below
        raw = ""
    if not raw:
        raw = f"node:{uuid.getnode():012x}"
    return hashlib.sha256(f"pdf-occlusion-device:{raw}".encode()).hexdigest()


def call(path: str, body: Optional[dict] = None, token: Optional[str] = None,
         timeout: float = 120.0) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(server() + path, data=data, method="POST" if data is not None else "GET")
    req.add_header("content-type", "application/json")
    req.add_header("user-agent", "pdf-occlusion-addon")
    req.add_header("x-device", device_id())
    req.add_header("x-addon-version", VERSION)
    if token:
        req.add_header("authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read() or b"{}")
        except ValueError:
            payload = {}
        raise ServerError(e.code, payload.get("error") or f"Server error {e.code}", payload)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ServerError(0, f"Could not reach the PDF Occlusion server ({e}).")


def download(path: str, dest: str, token: Optional[str] = None,
             timeout: float = 120.0, max_bytes: int = 100 * 1024 * 1024) -> int:
    """GET path into the file dest (written whole or not at all); returns its
    size. Same headers as call()."""
    req = urllib.request.Request(server() + path, method="GET")
    req.add_header("user-agent", "pdf-occlusion-addon")
    req.add_header("x-device", device_id())
    req.add_header("x-addon-version", VERSION)
    if token:
        req.add_header("authorization", f"Bearer {token}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    size = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res, open(tmp, "wb") as f:
            while True:
                chunk = res.read(1 << 16)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ServerError(413, "File too large")
                f.write(chunk)
        os.replace(tmp, dest)
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read() or b"{}")
        except ValueError:
            payload = {}
        raise ServerError(e.code, payload.get("error") or f"Server error {e.code}", payload)
    except (urllib.error.URLError, TimeoutError) as e:
        raise ServerError(0, f"Could not reach the PDF Occlusion server ({e}).")
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return size


def in_background(fn, done):
    """Run fn() off the main thread; done(result, error) back on it."""
    def run():
        try:
            out, err = fn(), None
        except Exception as e:      # noqa: BLE001 - handed to the caller
            out, err = None, e
        mw.taskman.run_on_main(lambda: done(out, err))
    threading.Thread(target=run, daemon=True).start()


# ------------------------------------------------------------------ slide words

def _page_words(path: str, page_index: int, scale: float) -> list:
    """The PDF's own words on one page: [(text, x0, y0, x1, y1)] in image px."""
    from .pdf_renderer import _import_pdfium
    pdfium = _import_pdfium()
    words, doc = [], pdfium.PdfDocument(path)
    try:
        page = doc[page_index]
        _, page_h = page.get_size()
        tp = page.get_textpage()
        try:
            text = tp.get_text_range()
            cur = None
            for i in range(min(tp.count_chars(), len(text))):
                ch = text[i]
                if ch.isspace():
                    if cur:
                        words.append(cur)
                        cur = None
                    continue
                try:
                    left, bottom, right, top = tp.get_charbox(i)
                except Exception:
                    continue
                if right <= left or top <= bottom:
                    continue
                # pdfium marks a hyphen that breaks a word over two lines as
                # U+FFFE: the word is whole without it (as _tidy_page_text does)
                if ch == "\ufffe":
                    ch = ""
                if cur is None:
                    cur = [ch, left, bottom, right, top]
                else:
                    cur = [cur[0] + ch, min(cur[1], left), min(cur[2], bottom),
                           max(cur[3], right), max(cur[4], top)]
            if cur:
                words.append(cur)
        finally:
            tp.close()
            page.close()
    finally:
        doc.close()
    return [(t, l * scale, (page_h - tp_) * scale, r * scale, (page_h - b) * scale)
            for t, l, b, r, tp_ in words if r - l > 0.5 and tp_ - b > 0.5]


def _group_lines(words: list) -> list:
    """Words in reading order -> lines: a word joins the previous one's line
    when its middle falls inside that word's height and it starts to its right."""
    lines = []
    for w in words:
        mid = (w[2] + w[4]) / 2
        last = lines[-1][-1] if lines else None
        if last and last[2] <= mid <= last[4] and w[1] >= last[1] and w[1] - last[3] < 3 * (last[4] - last[2]):
            lines[-1].append(w)
        else:
            lines.append([w])
    return lines


def read_picture_text(image: QImage) -> list:
    """Text recognition for one slide, safe to run on a worker thread (the recogniser
    is a separate process; the QImage is the caller's own copy). [] if unavailable."""
    if not ocr.available():
        return []
    try:
        return ocr.recognize(image)
    except ocr.OcrError:
        return []


def slide_lines(path: str, page_index: int, scale: float, image: QImage, read=None) -> list:
    """Every line of text on a slide, as [{"id", "src", "words": [...]}].
    `read` is the slide's text recognition when it was already done elsewhere."""
    found = _group_lines(_page_words(path, page_index, scale))
    out, wid = [], 0
    for ln in found:
        out.append({"id": f"L{len(out)}", "src": "text", "words": [
            {"t": t, "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0} for t, x0, y0, x1, y1 in ln]})
    if read is not None or ocr.available():
        known = [w for ln in out for w in ln["words"]]
        if read is None:
            read = read_picture_text(image)
        extra = []
        for x, y, w, h, t in read:
            cx, cy = x + w / 2, y + h / 2
            if any(k["x"] - 2 <= cx <= k["x"] + k["w"] + 2 and k["y"] - 2 <= cy <= k["y"] + k["h"] + 2
                   for k in known):
                continue    # the text layer already has this word
            extra.append((t, x, y, x + w, y + h))
        for ln in _group_lines(sorted(extra, key=lambda r: (round(r[2] / 10), r[1]))):
            out.append({"id": f"L{len(out)}", "src": "ocr", "words": [
                {"t": t, "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0} for t, x0, y0, x1, y1 in ln]})
    for ln in out:
        for w in ln["words"]:
            w["id"] = f"w{wid}"
            wid += 1
    return out


def slide_payload(n: int, image: QImage, lines: list) -> dict:
    img = image
    if img.width() * img.height() > MAX_PIXELS:
        f = (MAX_PIXELS / (img.width() * img.height())) ** 0.5
        img = img.scaled(int(img.width() * f), int(img.height() * f),
                         Qt.AspectRatioMode.IgnoreAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.convertToFormat(QImage.Format.Format_RGB32).save(buf, "JPEG", 85)
    return {
        "n": n, "w": image.width(), "h": image.height(),
        "media_type": "image/jpeg",
        "image": base64.b64encode(bytes(buf.data())).decode(),
        "lines": [{"id": ln["id"], "x": ln["words"][0]["x"], "y": ln["words"][0]["y"],
                   "ocr": ln["src"] == "ocr", "text": " ".join(w["t"] for w in ln["words"])}
                  for ln in lines],
    }


def _page_text(path: str, page_index: int, scale: float) -> str:
    try:
        return "\n".join(" ".join(w[0] for w in ln) for ln in _group_lines(_page_words(path, page_index, scale)))
    except Exception:       # noqa: BLE001 - a page that can't be read is sent empty
        return ""


def _thumb(image: QImage, width: int = 900) -> str:
    img = image.scaledToWidth(min(width, image.width()), Qt.TransformationMode.SmoothTransformation)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.convertToFormat(QImage.Format.Format_RGB32).save(buf, "JPEG", 70)
    return base64.b64encode(bytes(buf.data())).decode()


def atomic_payload(n: int, image: QImage, lines: list) -> dict:
    """One slide for the atomic card writer: the plain slide and its text."""
    img = image
    if img.width() * img.height() > MAX_PIXELS:
        f = (MAX_PIXELS / (img.width() * img.height())) ** 0.5
        img = img.scaled(int(img.width() * f), int(img.height() * f),
                         Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.convertToFormat(QImage.Format.Format_RGB32).save(buf, "JPEG", 85)
    return {"n": n, "media_type": "image/jpeg", "image": base64.b64encode(bytes(buf.data())).decode(),
            "text": "\n".join(" ".join(w["t"] for w in ln["words"]) for ln in lines), "_scale": 1.0}


def document_payload(dlg, doc: dict, prepared: list, notes: str) -> dict:
    """The whole PDF, for the server's first read: every page's text (the
    text layer; text recognition only where it already ran, on the slides
    being occluded), a few page images, and the notes."""
    start, count = doc["start"], doc["count"]
    read = {gidx - start: "\n".join(" ".join(w["t"] for w in ln["words"]) for ln in lines)
            for gidx, lines in ((p[0], p[3]) for p in prepared)}
    pages = []
    for local in range(min(count, 400)):
        text = _page_text(doc["path"], local, dlg._render_scale) or read.get(local, "")
        pages.append({"n": local + 1, "text": text[:3000]})
    step = max(1, count // 6)
    thumbs = [{"n": i + 1, "media_type": "image/jpeg", "image": _thumb(dlg._page_image(start + i))}
              for i in range(0, count, step)][:6]
    return {"pages": pages, "thumbs": thumbs, "notes": (notes or "")[:12000]}


# ------------------------------------------------------------------ plan -> boxes
# The same targets ankify's plans use: a phrase, whole lines, a phrase as one
# block, lines one box each, or a hand-placed rect.

def _norm(tok: str) -> str:
    tok = unicodedata.normalize("NFKC", tok).lower()
    return re.sub(r"^\W+|\W+$", "", tok)


def _union(rects):
    x0 = min(r[0] for r in rects)
    y0 = min(r[1] for r in rects)
    x1 = max(r[0] + r[2] for r in rects)
    y1 = max(r[1] + r[3] for r in rects)
    return [x0, y0, x1 - x0, y1 - y0]


def _stacks(rects):
    """A range of lines -> one box per run of lines that sit on top of each
    other. Labels read off a figure are numbered row by row, so "L20-L23"
    can be two labels on opposite sides of the drawing; one box around all
    of them would cover the figure between."""
    out = []
    for r in sorted(rects, key=lambda r: r[1]):
        for c in out:
            gap = r[1] - (c[1] + c[3])
            overlap = min(r[0] + r[2], c[0] + c[2]) - max(r[0], c[0])
            if gap < 1.2 * r[3] and overlap > 0:
                c[:] = _union([c, r])
                break
        else:
            out.append(list(r))
    return out


def _pad(r, W, H, ocr=False):
    pad = max(3.0, 0.15 * r[3]) if r[3] < 120 else 6.0
    # text recognition places words less exactly than a PDF's own text
    # layer, mostly at their ends, so its boxes get more room sideways
    side = max(pad, 0.25 * min(r[3], 60)) if ocr else pad
    x0, y0 = max(0, r[0] - side), max(0, r[1] - pad)
    x1, y1 = min(W, r[0] + r[2] + side), min(H, r[1] + r[3] + pad)
    return [int(round(x0)), int(round(y0)), int(round(x1 - x0)), int(round(y1 - y0))]


class _Page:
    def __init__(self, lines, W, H):
        self.W, self.H = W, H
        self.lines = {ln["id"]: ln for ln in lines}
        self.seq = [(w, ln["id"]) for ln in lines for w in ln["words"] if _norm(w["t"])]
        self.used = set()

    def _line_ids(self, spec):
        ids = []
        for part in spec.split(","):
            m = re.fullmatch(r"L(\d+)(?:\s*-\s*L?(\d+))?", part.strip())
            if not m:
                raise ValueError(f"bad line range {spec!r}")
            ids += [f"L{k}" for k in range(int(m.group(1)), int(m.group(2) or m.group(1)) + 1)]
        missing = [k for k in ids if k not in self.lines]
        if missing:
            raise ValueError(f"no line {missing[0]}")
        return ids

    def lines_rects(self, spec, each=False):
        rects = [_union([[w["x"], w["y"], w["w"], w["h"]] for w in self.lines[i]["words"]])
                 for i in self._line_ids(spec)]
        return rects if each else _stacks(rects)

    def phrase(self, text, line=None, occurrence=None):
        toks = [t for t in (_norm(t) for t in str(text).split()) if t]
        if not toks:
            raise ValueError("empty phrase")
        hits = [s for s in range(len(self.seq) - len(toks) + 1)
                if all(_norm(self.seq[s + k][0]["t"]) == toks[k] for k in range(len(toks)))
                and (line is None or self.seq[s][1] == line)]
        if not hits:
            raise ValueError(f"not on the slide: {text!r}")
        if occurrence and int(occurrence) <= len(hits):
            start = hits[int(occurrence) - 1]
        else:
            start = next((h for h in hits if h not in self.used), hits[0])
        self.used.update(range(start, start + len(toks)))
        by_line = {}
        for w, lid in self.seq[start:start + len(toks)]:
            by_line.setdefault(lid, []).append([w["x"], w["y"], w["w"], w["h"]])
        return [_union(r) for r in by_line.values()]

    def uses_ocr(self, t):
        """Does a target land on recognised text (as opposed to the text layer)?"""
        try:
            if isinstance(t, str) and re.fullmatch(r"L\d+(\s*[-,]\s*L?\d+)*", t.strip()):
                return any(self.lines[i].get("src") == "ocr" for i in self._line_ids(t))
            if isinstance(t, dict) and "lines" in t:
                return any(self.lines[i].get("src") == "ocr" for i in self._line_ids(t["lines"]))
        except (ValueError, KeyError):
            return False
        return any(ln.get("src") == "ocr" for ln in self.lines.values()) and not any(
            ln.get("src") == "text" for ln in self.lines.values())

    def resolve(self, t):
        """One target -> (rects, already padded)."""
        if isinstance(t, str):
            if re.fullmatch(r"L\d+(\s*[-,]\s*L?\d+)*", t.strip()):
                return self.lines_rects(t), False
            return self.phrase(t), False
        if isinstance(t, dict):
            if "rect" in t:
                x, y, w, h = (float(v) for v in t["rect"])
                return [[int(x), int(y), int(w), int(h)]], True
            if "lines" in t:
                return self.lines_rects(t["lines"], bool(t.get("each"))), False
            if "text" in t:
                rects = self.phrase(t["text"], t.get("line"), t.get("occurrence"))
                return ([_union(rects)] if t.get("block") else rects), False
        raise ValueError(f"unreadable target {t!r}")


def _whole_lines(rects, lines):
    """Text lines (not figure labels) that these rects cover completely."""
    full = []
    for i, ln in enumerate(lines):
        if ln.get("src") == "ocr" or not ln["words"]:
            continue
        inside = [any(r[0] <= w["x"] + w["w"] / 2 <= r[0] + r[2] and r[1] <= w["y"] + w["h"] / 2 <= r[1] + r[3]
                      for r in rects) for w in ln["words"]]
        if all(inside):
            full.append(i)
    return full


def _merge_bare_siblings(cards, lines):
    """With every box covered at once, two cards that each hide a whole line of
    a list look identical. Neighbouring cards like that become one card, which
    asks for the list under its heading."""
    bare = []
    for k, (rects, _) in enumerate(cards):
        full = _whole_lines(rects, lines)
        if full and len(full) <= 2:
            bare.append((k, full))
    groups, cur = [], []
    for k, full in bare:
        if cur and full[0] - cur[-1][1][-1] <= 1 and abs(lines[full[0]]["words"][0]["x"] - lines[cur[-1][1][0]]["words"][0]["x"]) < 60:
            cur.append((k, full))
        else:
            if len(cur) > 1:
                groups.append(cur)
            cur = [(k, full)]
    if len(cur) > 1:
        groups.append(cur)
    drop = set()
    for g in groups:
        head = g[0][0]
        for k, _ in g[1:]:
            cards[head][0].extend(cards[k][0])
            drop.add(k)
    return [c for k, c in enumerate(cards) if k not in drop]


def _separate(cards):
    """Padding can make the boxes of two neighbouring labels overlap, and an
    overlap clips the edge of the other card's words. Split each such overlap
    down the middle, across whichever axis it is thinner on."""
    boxes = [(k, r) for k, (rects, _q) in enumerate(cards) for r in rects]
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            (ki, a), (kj, b) = boxes[i], boxes[j]
            if ki == kj:
                continue
            ox = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
            oy = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
            if ox <= 0 or oy <= 0:
                continue
            # only padding-sized overlaps: a real overlap is a choice
            if ox > 0.5 * min(a[2], b[2]) and oy > 0.5 * min(a[3], b[3]):
                continue
            if oy <= ox:
                top, bot = (a, b) if a[1] < b[1] else (b, a)
                mid = (top[1] + top[3] + bot[1]) / 2
                cut = top[1] + top[3] - mid
                top[3] = int(round(top[3] - cut))
                bot[3] = int(round(bot[3] - (mid - bot[1])))
                bot[1] = int(round(mid))
            else:
                left, right = (a, b) if a[0] < b[0] else (b, a)
                mid = (left[0] + left[2] + right[0]) / 2
                cut = left[0] + left[2] - mid
                left[2] = int(round(left[2] - cut))
                right[2] = int(round(right[2] - (mid - right[0])))
                right[0] = int(round(mid))


def plan_to_boxes(cards: list, lines: list, W: int, H: int, next_group: int):
    """One slide's cards -> (boxes, cards made, cards dropped)."""
    page, resolved, dropped = _Page(lines, W, H), [], 0
    for card in cards or []:
        if isinstance(card, (str, list)) or not isinstance(card, dict) or "hide" not in card:
            card = {"hide": card}
        targets = card.get("hide")
        if isinstance(targets, (str, dict)):
            targets = [targets]
        rects, raw, ocr = [], [], False
        try:
            for t in targets or []:
                got, padded = page.resolve(t)
                if padded:
                    rects += got
                else:
                    raw += got
                    ocr = ocr or page.uses_ocr(t)
        except (ValueError, KeyError, TypeError):
            dropped += 1
            continue
        # the lines of one multi-line label, however they were named: one
        # box, not one per line
        rects += [_pad(r, W, H, ocr) for r in (_stacks(raw) if len(raw) > 1 else raw)]
        rects = [r for r in rects if r[2] > 2 and r[3] > 2]
        if not rects:
            dropped += 1
            continue
        resolved.append((rects, card.get("q", "")))
    resolved = _merge_bare_siblings(resolved, lines)
    _separate(resolved)
    out = []
    for rects, _q in resolved:
        grouped = len(rects) > 1
        guid = uuid.uuid4().hex if grouped else None
        for r in rects:
            out.append({"x": r[0], "y": r[1], "w": r[2], "h": r[3],
                        "group": next_group if grouped else None, "group_uid": guid,
                        "shape": "rect", "mode": None, "note": "", "id": uuid.uuid4().hex})
        next_group += grouped
    return out, len(resolved), dropped

# ------------------------------------------------------------------ sign in

class SignIn:
    """Link this Anki to an account: the site approves a code, we collect a key."""

    def __init__(self, parent, on_done):
        self.parent, self.on_done = parent, on_done
        self.timer, self.started = None, 0.0

    def start(self):
        telemetry.track("sign_in_start")

        def go():
            label = f"Anki on {os.uname().nodename}" if hasattr(os, "uname") else "Anki on Windows"
            return call("/v1/link/start", {"label": label[:80]})
        in_background(go, self._started)

    def _started(self, res, err):
        if err:
            telemetry.track("error", where="sign_in", message=str(err)[:200])
            showWarning(str(err), parent=self.parent, title="PDF Occlusion")
            return
        self.code, self.secret = res["code"], res["secret"]
        webbrowser.open(res["url"])
        self.box = QProgressDialog(
            f"Your browser opened a page showing code {self.code}.\n"
            "Sign in with Google there, then click “link this anki”.",
            "Cancel", 0, 0, self.parent)
        self.box.setWindowTitle("Sign In")
        # in front of the window until signed in or cancelled
        self.box.setWindowModality(Qt.WindowModality.WindowModal)
        self.box.setMinimumDuration(0)
        self.box.canceled.connect(self._cancel)
        self.box.rejected.connect(self._cancel)  # Esc hides the box without canceled
        self.box.show()
        self.started = time.time()
        self.timer = QTimer(self.parent)
        self.timer.timeout.connect(self._poll)
        self.timer.start(2000)

    def _cancel(self):
        # close() also emits canceled, but by then a finished sign-in has stopped the timer
        if self.timer:
            telemetry.track("sign_in_cancel", seconds=round(time.time() - self.started))
        self._stop()

    def _stop(self):
        if self.timer:
            self.timer.stop()
            self.timer = None

    def _poll(self):
        if time.time() - self.started > 600:
            self._stop()
            self.box.close()
            showWarning("The sign-in code expired. Try again.", parent=self.parent, title="PDF Occlusion")
            return
        self.timer.stop()

        def go():
            return call("/v1/link/poll", {"code": self.code, "secret": self.secret}, timeout=20)

        def done(res, err):
            if not self.timer and self.box.wasCanceled():
                return
            if err or res.get("status") != "linked":
                if self.timer:
                    self.timer.start(2000)
                return
            self._stop()
            self.box.close()
            _save_account({"token": res["token"], "email": res.get("email")})
            telemetry.track("sign_in_done")
            tooltip(f"Signed in as {res.get('email') or 'your account'}", parent=self.parent)
            self.on_done()
        in_background(go, done)


# ------------------------------------------------------------------ the panel

MAKES = [
    ("occlusion", "Boxes", "Hide the labels on each slide"),
    ("atomic", "Cards", "Fill in one missing word"),
    ("quiz", "Quiz", "Exam questions with answers"),
]
# Cloze card styles: how deep the cards go. The text is added to the
# student's own instructions when the cards are written.
CARD_STYLES = [
    ("complete", "Complete", ""),
    ("essentials", "Essentials", "Only what exams test most; skip anything secondary."),
    ("scratch", "From Scratch", "I am new to this topic: start with what each term means and build up; plain words."),
]
# Quiz styles, named for the kind of question rather than one exam; the
# caption says which exams each one is for. Values are the server's.
QUIZ_STYLES = [
    ("step1", "Basic Science", "Cases that ask why something happens. Suits Step 1, COMLEX, the MCAT, dental, pharmacy and nursing science, and course exams."),
    ("shelf", "Clinical", "Cases that ask what to do next. Suits Step 2 CK, shelf exams, NCLEX, PANCE and other clinical exams."),
    ("recall", "Quick Recall", "Short questions on one fact each, for any course or exam."),
    ("custom", "Custom", "Your own style. Describe it in Instructions below."),
]
QUIZ_COUNT = (5, 40)       # the server's limits


def _credits_left(b: dict):
    """The one balance; a server from before credits says pages_left."""
    if not b:
        return None
    v = b.get("credits_left", b.get("pages_left"))
    return int(v) if v is not None else None


def _initial_icon(email: str, c: dict, size: int = 26, credits=None):
    from aqt.qt import QIcon, QPainter, QPixmap, QColor, QRectF, QFont
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QColor(0, 0, 0, 0))
    p.setBrush(QColor(c["accent"]))
    p.drawEllipse(QRectF(1, 1, size - 2, size - 2))
    f = QFont(); f.setPixelSize(12); f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("#ffffff"))
    p.drawText(QRectF(0, 0, size, size), int(Qt.AlignmentFlag.AlignCenter), (email or "?")[:1].upper())
    p.end()
    return QIcon(pm)


class _Example(QAbstractButton):
    """One thing Generate can make: an example of it, its name and what it does."""

    H, EX_W = 86, 140

    def __init__(self, kind: str, name: str, what: str, c: dict):
        super().__init__()
        self.kind, self.what, self.c = kind, what, c
        self.setText(name)
        self.setAccessibleDescription(what)
        self.setCheckable(True)
        self.setFixedHeight(self.H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.pic = (QPixmap(os.path.join(os.path.dirname(__file__), "example-boxes.png"))
                    if kind == "occlusion" else None)

    def enterEvent(self, e):
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.update()
        super().leaveEvent(e)

    def paintEvent(self, _e):
        c = self.c
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        on = self.isChecked()
        w = 2.0 if on else 1.0
        box = QRectF(self.rect()).adjusted(w / 2, w / 2, -w / 2, -w / 2)
        shape = QPainterPath()
        shape.addRoundedRect(box, 10, 10)
        p.fillPath(shape, QColor(c["btn_hover"] if self.underMouse() else c["btn"]))
        p.save()
        p.setClipPath(shape)
        ex = QRectF(0, 0, self.EX_W, self.height())
        p.fillRect(ex, QColor(c["stage"]))
        self._example(p, ex)
        p.restore()
        p.setPen(QPen(QColor(c["accent"] if on or self.hasFocus() else c["btn_line"]), w))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(shape)

        # the name, and under it what it does
        x, width = self.EX_W + 12, self.width() - self.EX_W - 20
        name, what = QFont(self.font()), QFont(self.font())
        name.setPixelSize(14)
        name.setWeight(QFont.Weight.DemiBold)
        what.setPixelSize(13)
        wrap = int(Qt.TextFlag.TextWordWrap)
        nh = QFontMetrics(name).height()
        wr = QFontMetrics(what).boundingRect(QRect(0, 0, int(width), 200), wrap, self.what)
        y = (self.height() - nh - wr.height()) / 2
        p.setFont(name)
        p.setPen(QColor(c["text"]))
        p.drawText(QRectF(x, y, width, nh), 0, self.text())
        p.setFont(what)
        p.setPen(QColor(c["sub"]))
        p.drawText(QRectF(x, y + nh, width, wr.height() + 2), wrap, self.what)
        p.end()

    def _example(self, p, ex):
        if self.pic is not None:
            if not self.pic.isNull():
                h = ex.width() * self.pic.height() / self.pic.width()
                p.drawPixmap(QRectF(0, (ex.height() - h) / 2, ex.width(), h), self.pic, QRectF(self.pic.rect()))
            return
        f = QFont(self.font())
        f.setPixelSize(10)
        fm, lh = QFontMetrics(f), 13
        lines = (["", "ribosomes begin to be", "built."] if self.kind == "atomic"
                 else ["A cell cannot make", "ribosomes. Which part", "has failed?", "", ""])
        paper = QRectF(4, 0, ex.width() - 8, len(lines) * lh + 10)
        paper.moveTop((ex.height() - paper.height()) / 2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 22))
        p.drawRoundedRect(paper.adjusted(0, 1, 0, 1.5), 6, 6)
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(paper, 6, 6)
        ink, left = QColor("#1d1d1f"), paper.left() + 9
        p.setFont(f)

        def text(x, i, s, col=ink):
            p.setPen(col)
            p.drawText(QPointF(x, paper.top() + 5 + i * lh + fm.ascent() + (lh - fm.height()) / 2), s)

        for i, s in enumerate(lines):
            text(left, i, s)
        if self.kind == "atomic":
            text(left, 0, "The ")
            x = left + fm.horizontalAdvance("The ")
            bold = QFont(f)
            bold.setBold(True)
            cw = QFontMetrics(bold).horizontalAdvance("[...]") + 10
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#efebf8"))
            p.drawRoundedRect(QRectF(x, paper.top() + 5, cw, lh), 3, 3)
            p.setFont(bold)
            text(x + 5, 0, "[...]", QColor("#5b4796"))
            p.setFont(f)
            text(x + cw + 3, 0, "is where")
        else:
            for i, s in ((3, "Golgi apparatus"), (4, "Nucleolus")):
                p.setPen(QPen(QColor("#3a3a3c"), 1.2))
                p.setBrush(QColor("#6e5aa8") if i == 4 else Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(left + 4, paper.top() + 5 + i * lh + lh / 2), 3.4, 3.4)
                text(left + 13, i, s)


class _Instructions(QPlainTextEdit):
    """One line until there is more in it: the settings do the work, this only adds to them."""

    def __init__(self, text: str):
        super().__init__(text)
        self.setObjectName("instructions")
        self.setTabChangesFocus(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.document().documentLayout().documentSizeChanged.connect(lambda _s: self._grow())
        self._grow()

    def _grow(self):
        lines = max(1, min(5, int(self.document().size().height())))
        self.setFixedHeight(lines * QFontMetrics(self.font()).lineSpacing() + 18)


class GeneratePanel(QFrame):
    """What to make from the lecture, and how: a panel at the right of the slide.

    owner is the PDF Occlusion window. It answers generate_slides() (the
    lecture's slides, which of them have boxes, the one on show and whether
    there is a notes PDF) and shows set_ticks() on its slide list."""

    WIDTH = 332
    start = pyqtSignal(dict, list)     # the settings, the slides (window indexes)
    closed = pyqtSignal()

    def __init__(self, owner, primary_qss: str):
        super().__init__(owner)
        from . import pdf_occlusion_dialog as D
        self.owner = owner
        self.c = D._colors()
        self.setObjectName("generatePanel")
        self.setFixedWidth(self.WIDTH)
        self.setStyleSheet(self._qss(self.c))
        s = settings()
        self.saved = s
        self.balance, self.free_pages = None, 0     # free_pages: what a new account gets here
        # slides this computer can make before signing in, the credit packs on
        # sale and the most slides in one run: the server says
        self.guest_left, self.packs, self.max_slides = 0, [], 150
        self.make = s.get("make") if s.get("make") in [m[0] for m in MAKES] else "occlusion"
        self.scope, self.ticked = s.get("scope"), set()     # ticked: slides chosen one by one (scope "picked")
        self.short = False
        self.lecture = None
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # the name, the account and its credits, close
        head = QHBoxLayout()
        head.setContentsMargins(14, 9, 8, 9)
        head.setSpacing(6)
        title = QLabel("Generate")
        title.setObjectName("genTitle")
        self.credit_badge = QLabel()
        self.credit_badge.setObjectName("creditBadge")
        self.credit_badge.setFixedHeight(17)
        self.acct_btn = QToolButton()
        self.acct_btn.setObjectName("acct")
        self.acct_btn.setAccessibleName("Account")
        self.acct_btn.setIconSize(QSize(24, 24))
        self.acct_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.acct_menu = QMenu(self)
        self.acct_menu.aboutToShow.connect(self._fill_account_menu)
        self.acct_btn.setMenu(self.acct_menu)
        x = QToolButton()
        x.setObjectName("genClose")
        x.setAccessibleName("Close")
        x.setIcon(_close_icon(self.c))
        x.setIconSize(QSize(12, 12))
        x.setFixedSize(26, 26)
        x.clicked.connect(self.close_panel)
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(self.credit_badge)
        head.addWidget(self.acct_btn)
        head.addWidget(x)
        root.addLayout(head)

        inner = QWidget()
        inner.setObjectName("genInner")
        col = QVBoxLayout(inner)
        col.setContentsMargins(14, 2, 14, 14)
        col.setSpacing(14)

        # what to make
        tiles = QVBoxLayout()
        tiles.setSpacing(8)
        self.make_group = QButtonGroup(self)
        self.make_btns = {}
        for value, label, what in MAKES:
            b = _Example(value, label, what, self.c)
            b.setChecked(value == self.make)
            self.make_group.addButton(b)
            self.make_btns[value] = b
            b.toggled.connect(lambda on, v=value: on and self._set_make(v))
            tiles.addWidget(b)
        col.addLayout(tiles)

        # how: each choice with a few words beside its name saying what it does
        self._rows, self._notes = {}, {}
        self.scope_seg, self.scope_btns = self._segmented()
        self._add_row(col, "scope", "Slides", self.scope_seg)
        self.density_seg, self.density_btns = self._segmented(DENSITY[2], s["density"])
        self._add_row(col, "density", "Amount", self.density_seg)
        styles = [v for v, _, _ in CARD_STYLES]
        self.card_seg, self.card_btns = self._segmented(
            [(v, n) for v, n, _ in CARD_STYLES],
            s.get("card_style") if s.get("card_style") in styles else "complete")
        self._add_row(col, "card_style", "Style", self.card_seg)

        self.quiz_style = QComboBox()
        for v, n, _ in QUIZ_STYLES:
            self.quiz_style.addItem(n, v)
        self.quiz_style.setCurrentIndex(max(0, self.quiz_style.findData(s.get("quiz_style"))))
        self.quiz_style.currentIndexChanged.connect(lambda _i: self._refresh())
        self.exams = QLabel()
        self.exams.setObjectName("note")
        self.exams.setWordWrap(True)
        self._add_row(col, "quiz_style", "Style", self.quiz_style, self.exams)

        self.quiz_count = QSpinBox()
        self.quiz_count.setObjectName("count")
        self.quiz_count.setRange(*QUIZ_COUNT)
        self.quiz_count.setValue(int(s.get("quiz_count") or 20))
        self.quiz_count.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.quiz_count.setFixedWidth(72)
        self.quiz_count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.quiz_count.valueChanged.connect(lambda _v: self._refresh())
        row = QWidget()
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(QLabel("Questions"))
        rl.addStretch(1)
        rl.addWidget(self.quiz_count)
        self._rows["quiz_count"] = row
        col.addWidget(row)

        self.notes = QCheckBox("Use the Notes PDF")
        self.notes.setChecked(bool(s["use_notes"]))
        self._rows["notes"] = self.notes
        col.addWidget(self.notes)

        # image occlusion's finer settings, folded away
        self.more_toggle = QPushButton()
        self.more_toggle.setObjectName("link")
        self.more_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_toggle.clicked.connect(lambda: self._show_more(self.more.isHidden()))
        self.more = QWidget()
        form = QVBoxLayout(self.more)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(12)
        self.combos = {}
        for item in MORE:
            self._add_row(form, item[0], item[1], self._combo(item, s))
        self.skip_admin = QCheckBox("Skip Title, Objective and Reference Slides")
        self.skip_admin.setChecked(bool(s["skip_admin"]))
        form.addWidget(self.skip_admin)
        col.addWidget(self.more_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        col.addWidget(self.more)

        self.custom = _Instructions(s["custom"])
        self.custom.textChanged.connect(self._refresh)
        col.addWidget(self.custom)
        col.addStretch(1)

        scroll = QScrollArea()
        scroll.setObjectName("genScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

        # the one button says what pressing it does; under it, what that uses
        foot = QFrame()
        foot.setObjectName("genFoot")
        fl = QVBoxLayout(foot)
        fl.setContentsMargins(14, 12, 14, 14)
        fl.setSpacing(8)
        self.start_btn = QPushButton()
        self.start_btn.setStyleSheet(primary_qss)
        self.start_btn.setFixedHeight(36)
        self.start_btn.clicked.connect(self._press)
        # out of credits: a friend is the other way to get some
        self.refer_btn = QPushButton("Refer a Friend")
        self.refer_btn.setObjectName("secondary")
        self.refer_btn.clicked.connect(self._refer)
        self.refer_btn.hide()
        # what is missing, when the credits don't cover the slides chosen
        self.short_label = QLabel()
        self.short_label.setWordWrap(True)
        self.short_label.hide()
        self.need_label, self.left_label = QLabel(), QLabel()
        self.need_label.setObjectName("need")
        self.left_label.setObjectName("note")
        # beside the free slides: signing in for all of those chosen
        self.sign_link = QPushButton()
        self.sign_link.setObjectName("link")
        self.sign_link.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sign_link.clicked.connect(self._sign)
        self.sign_link.hide()
        cost = QHBoxLayout()
        cost.addWidget(self.need_label)
        cost.addWidget(self.sign_link)
        cost.addStretch(1)
        cost.addWidget(self.left_label)
        fl.addWidget(self.short_label)
        fl.addWidget(self.start_btn)
        fl.addWidget(self.refer_btn)
        fl.addLayout(cost)
        root.addWidget(foot)

        # Return belongs to Create in the window's top bar, and a click here
        # must not take the keys from the slide
        for b in self.findChildren(QAbstractButton):
            if isinstance(b, QPushButton):
                b.setAutoDefault(False)
            if not isinstance(b, _Example):
                b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._show_more(bool(s.get("show_more")))
        self._set_make(self.make)
        telemetry.watch_buttons(self, "auto_occlude")
        # back from the sign-in or pricing page: the balance may have changed
        QApplication.instance().applicationStateChanged.connect(self._app_state)
        self._load_balance()

    # --- building blocks --------------------------------------------------
    @staticmethod
    def _qss(c: dict) -> str:
        caret = os.path.join(os.path.dirname(__file__), "caret_muted.svg").replace("\\", "/")
        return (
            f"QFrame#generatePanel {{ background:{c['window']}; border:none; border-left:1px solid {c['line']}; }}"
            f"QScrollArea#genScroll, QWidget#genInner {{ background:{c['window']}; border:none; }}"
            f"QFrame#genFoot {{ background:{c['window']}; border:none; border-top:1px solid {c['line']}; }}"
            f"QLabel, QCheckBox {{ color:{c['text']}; font-size:13px; }}"
            f"QLabel#genTitle {{ font-size:15px; font-weight:600; }}"
            f"QLabel#note, QLabel#need {{ color:{c['sub']}; }}"
            f"QLabel#need[short=\"true\"] {{ color:#d93025; }}"
            f"QLabel#creditBadge {{ color:{c['accent']}; background:{c['btn']}; border:1px solid {c['accent']};"
            f" border-radius:8px; padding:0 6px; font-size:10px; font-weight:600; min-height:15px; }}"
            f"QSpinBox#count {{ background:{c['btn']}; color:{c['text']}; border:1px solid {c['btn_line']};"
            f" border-radius:7px; padding:3px 4px; min-height:24px; }}"
            f"QToolButton#acct, QToolButton#genClose {{ border:none; background:transparent; padding:0; border-radius:6px; }}"
            f"QToolButton#genClose:hover {{ background:{c['hover']}; }}"
            f"QToolButton#acct::menu-indicator {{ image:none; width:0; }}"
            f"QPushButton#link {{ border:none; background:transparent; color:{c['accent']};"
            f" padding:0; text-align:left; font-size:13px; }}"
            f"QPlainTextEdit#instructions {{ background:{c['btn']}; color:{c['text']};"
            f" border:1px solid {c['btn_line']}; border-radius:7px; padding:3px 5px; font-size:13px; }}"
            f"QPlainTextEdit#instructions:focus {{ border-color:{c['accent']}; }}"
            f"QComboBox {{ background:{c['btn']}; color:{c['text']}; border:1px solid {c['btn_line']};"
            f" border-radius:7px; padding:0 10px; min-height:30px; font-size:13px; }}"
            f"QComboBox::drop-down {{ border:none; width:26px; }}"
            f"QComboBox::down-arrow {{ image:url(\"{caret}\"); width:10px; height:10px; }}"
            f"QFrame#seg QToolButton#segBtn {{ padding:0 4px; color:{c['text']}; font-size:13px; }}"
        )

    def _segmented(self, options=(), current=None):
        seg = QFrame()
        seg.setObjectName("seg")
        seg.setFixedHeight(34)
        row = QHBoxLayout(seg)
        row.setContentsMargins(3, 3, 3, 3)
        row.setSpacing(2)
        seg._row, seg._group = row, QButtonGroup(seg)
        btns = {}
        for value, label in options:
            self._seg_add(seg, btns, value, label, value == current, self._refresh)
        return seg, btns

    def _seg_add(self, seg, btns, value, label, checked, on_pick):
        b = QToolButton()
        b.setObjectName("segBtn")
        b.setText(label)
        b.setCheckable(True)
        b.setFixedHeight(28)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        b.setChecked(checked)
        b.clicked.connect(lambda _=False: on_pick())
        seg._group.addButton(b)
        seg._row.addWidget(b)
        btns[value] = b

    def _add_row(self, layout, key, label, widget, below=None):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        line = QHBoxLayout()
        line.addWidget(QLabel(label))
        line.addStretch(1)
        self._notes[key] = QLabel()
        self._notes[key].setObjectName("note")
        line.addWidget(self._notes[key])
        v.addLayout(line)
        v.addWidget(widget)
        if below is not None:
            v.addWidget(below)
        self._rows[key] = w
        layout.addWidget(w)

    def _combo(self, item, s) -> QComboBox:
        key, _, opts = item
        c = QComboBox()
        for value, text in opts:
            c.addItem(text, value)
        c.setCurrentIndex(max(0, c.findData(s[key])))
        self.combos[key] = c
        return c

    @staticmethod
    def _picked(btns, default):
        return next((k for k, b in btns.items() if b.isChecked()), default)

    # --- the slides ---------------------------------------------------------
    def slides(self) -> list:
        """The slides this run would use, as chosen by the buttons or by the ticks."""
        info = self.lecture or {}
        pages = info.get("pages", [])
        if self.make == "quiz" or self.scope == "all":
            return list(pages)
        if self.scope == "picked":
            return [i for i in pages if i in self.ticked]
        if self.scope == "current":
            return [info["current"]] if info else []
        return [i for i in pages if i not in info["boxed"]]

    def toggle_slide(self, row: int):
        """A tick in the slide list was clicked."""
        if self.make == "quiz" or row not in (self.lecture or {}).get("pages", []):
            return
        self.ticked = set(self.slides()) ^ {row}
        self.scope = "picked"
        self._scope_row()
        self._refresh()

    def _pick_scope(self):
        self.scope = self._picked(self.scope_btns, "all")
        self._refresh()

    def _scope_row(self):
        boxes = self.make == "occlusion"
        options = ([("current", "This Slide"), ("empty", "Unboxed"), ("all", "All")] if boxes
                   else [("current", "This Slide"), ("all", "All")])
        if self.scope != "picked" and self.scope not in dict(options):
            self.scope = "empty" if boxes else "all"
        seg = self.scope_seg
        if list(self.scope_btns) != [v for v, _ in options]:
            for b in self.scope_btns.values():
                seg._group.removeButton(b)
                seg._row.removeWidget(b)
                b.hide()
                b.deleteLater()
            self.scope_btns.clear()
            for value, label in options:
                self._seg_add(seg, self.scope_btns, value, label, False, self._pick_scope)
        seg._group.setExclusive(False)       # ticked by hand: none of them is on
        for v, b in self.scope_btns.items():
            b.setChecked(v == self.scope)
        seg._group.setExclusive(True)

    def slides_changed(self):
        """The slide on show, its boxes or the lecture changed."""
        before = self.lecture
        self.lecture = self.owner.generate_slides()
        if self.lecture is None:        # no PDF open yet
            self._refresh()
            return
        if before is None or before["pages"] != self.lecture["pages"]:
            if self.scope == "picked":
                self.scope = None
            self._set_make(self.make)
        else:
            self._refresh()

    # --- what is shown ------------------------------------------------------
    def _set_make(self, make: str):
        """Show only what applies to the chosen output."""
        self.make = make
        if self.lecture is None:
            self.lecture = self.owner.generate_slides()
        boxes, quiz = make == "occlusion", make == "quiz"
        self._scope_row()
        for key, on in (("scope", bool(self.lecture) and not quiz),     # a quiz is always made from the whole lecture
                        ("density", boxes), ("card_style", make == "atomic"),
                        ("quiz_style", quiz), ("quiz_count", quiz),
                        ("notes", bool((self.lecture or {}).get("notes")) and not quiz)):
            self._rows[key].setVisible(on)
        self.more_toggle.setVisible(boxes)
        if not boxes:
            self._show_more(False)
        if quiz and self.lecture and int(settings().get("quiz_count") or 0) == DEFAULTS["quiz_count"]:
            # a starting point that fits the lecture: about one question per two slides
            n = len((self.lecture or {}).get("pages", []))
            self.quiz_count.setValue(max(10, min(QUIZ_COUNT[1], round(n / 2))))
        self._refresh()

    def _show_more(self, on: bool):
        self.more.setVisible(on)
        self.more_toggle.setText("Fewer Settings" if on else "More Settings")

    def _refresh(self):
        self.owner.sync_sign_in()
        if not hasattr(self, "left_label"):
            return
        a, b = account(), self.balance or {}
        signed = bool(a.get("token"))
        left = _credits_left(b) if signed else None
        self.acct_btn.setVisible(signed)
        if signed:
            self.acct_btn.setIcon(_initial_icon(a.get("email") or "", self.c, 24))
        self.credit_badge.setVisible(left is not None)
        if left is not None:
            self.credit_badge.setText(f"{left:,}")
            self.credit_badge.setToolTip(f"{left:,} credits")

        make, quiz = self.make, self.make == "quiz"
        self._notes["density"].setText({"fewer": "Main labels only", "balanced": "Recommended",
                                        "more": "Every label and fact"}
                                       .get(self._picked(self.density_btns, "balanced"), ""))
        self._notes["card_style"].setText({"complete": "All key facts", "essentials": "High-yield only",
                                           "scratch": "Starts with definitions"}
                                          .get(self._picked(self.card_btns, "complete"), ""))
        style = self.quiz_style.currentData()
        self.exams.setText({v: e for v, _n, e in QUIZ_STYLES}.get(style, ""))
        own = quiz and style == "custom"       # the one style that is nothing without them
        self.custom.setPlaceholderText("Instructions" if own else "Instructions (Optional)")
        if not self.lecture:            # no PDF open yet: that comes first
            for w in (self.short_label, self.refer_btn, self.need_label, self.sign_link):
                w.hide()
            self.left_label.setText("")
            self.start_btn.setText("Open PDF")
            self.start_btn.setEnabled(True)
            return
        chosen, total = self.slides(), len(self.lecture["pages"])
        n, q = len(chosen), self.quiz_count.value()
        self.owner.set_ticks(None if quiz else set(chosen), self.lecture["pages"])
        costs = b.get("credit_costs") or {}
        # one balance: a credit per slide for boxes or cards, two per quiz question
        need = q * int(costs.get("question", 2)) if quiz else n * int(costs.get("slide", 1))
        self.short = signed and left is not None and need > left
        self.need = need
        # the first few slides can be made before signing in; a quiz can't
        self.guest = not signed and not quiz and n > 0 and self.guest_left > 0
        some = self.guest and n > self.guest_left       # only the first of those chosen
        too_many = not quiz and not self.guest and n > self.max_slides
        pack = self._pack_for(need - left) if self.short else None

        old = len([i for i in chosen if i in self.lecture["boxed"]]) if make == "occlusion" else 0
        self._notes["scope"].setText(
            f"{n:,} of {total:,}" + (", replaces boxes" + (f" on {old:,}" if old < n else "") if old else ""))

        self.short_label.setText(
            f"Generate takes up to {self.max_slides:,} slides at a time. Choose fewer in the slide list." if too_many
            else f"{'This quiz' if quiz else 'This PDF' if n == total else 'This'} needs {need:,} credits. "
                 f"You have {left:,}." if self.short else "")
        self.short_label.setVisible(too_many or self.short)
        refer = b.get("referral") or {}
        self.refer_btn.setVisible(self.short and not too_many
                                  and refer.get("friends", 0) < refer.get("friends_max", 0))
        self.refer_btn.setToolTip(f"{refer.get('credits', 0):,} credits each")
        self.need_label.setText(f"Uses {n:,} of your {self.guest_left:,} free slide{'s' if self.guest_left != 1 else ''}"
                                if self.guest else f"{need:,} credit{'s' if need != 1 else ''}")
        # signed out, there is no balance to compare with: only what an account comes with
        offer = not signed and not self.guest
        self.need_label.setVisible(not some and not offer)
        self.sign_link.setVisible(some)
        self.sign_link.setText(f"Sign In for All {n:,}" if n <= self.max_slides else "Sign In for More")
        self.need_label.setProperty("short", self.short)
        self.need_label.style().unpolish(self.need_label)
        self.need_label.style().polish(self.need_label)
        self.left_label.setText(f"New accounts get {self.free_pages:,} free credits" if offer and self.free_pages
                                else f"{left:,} left" if left is not None else "")

        what = "Make Boxes" if make == "occlusion" else "Make Cards"
        self.start_btn.setText(
            "Sign In" if not signed and not self.guest and not too_many
            else (f"Get {pack['credits']:,} Credits for {pack['amount']}" if pack else "Buy Credits")
            if self.short and not too_many
            else f"Try the First {self.guest_left:,} Slides Free" if some and self.guest_left > 1
            else "Try the First Slide Free" if some
            else f"Make {q:,} Questions" if quiz else what if not n
            else f"{what} on This Slide" if self.scope == "current"
            else f"{what} on {n:,} Slide{'s' if n != 1 else ''}")
        missing = own and not self.custom.toPlainText().strip()
        self.start_btn.setEnabled(not too_many and (
            (not signed and not self.guest) or self.short or (n > 0 and not missing)))

    def _pack_for(self, missing: int):
        """The pack to suggest: Medium, or Large when that is what covers what is missing.
        The pricing page has all of them."""
        packs = sorted((p for p in self.packs if p.get("id") != "pack_small"), key=lambda p: p["credits"])
        return next((p for p in packs if p["credits"] >= missing), packs[-1] if packs else None)

    def _from_server(self, b: dict):
        packs = b.get("packs")
        self.packs = [p for p in packs if isinstance(p, dict) and p.get("credits") and p.get("amount")] \
            if isinstance(packs, list) else []
        self.max_slides = int(b.get("max_slides") or 150)

    # --- account ----------------------------------------------------------
    def _app_state(self, state):
        if state == Qt.ApplicationState.ApplicationActive:
            self._load_balance()

    def _load_balance(self):
        def alive(then):
            def go(res, err):
                try:
                    then(res, err)
                except RuntimeError:      # closed before the answer came
                    pass
            return go
        a = account()
        if not a.get("token"):
            # how many credits a new account gets is the server's to say
            in_background(lambda: call("/v1/health", timeout=10), alive(self._got_health))
            return
        in_background(lambda: call("/v1/me", token=a["token"], timeout=20), alive(self._got_balance))

    def _got_health(self, res, err):
        if err or not isinstance(res, dict):
            return
        self.free_pages = int(res.get("free_credits") or res.get("free_pages") or 0)
        self._from_server(res)
        self.guest_left = int(res.get("guest_left") or 0)
        self._refresh()

    def _got_balance(self, me, err):
        if err:
            if isinstance(err, ServerError) and err.status == 401:
                sign_out()
            self.balance = None
        else:
            self.balance = me
            self._from_server(me)
        self._refresh()

    def _fill_account_menu(self):
        m = self.acct_menu
        m.clear()
        a = account()
        b = self.balance or {}
        m.addAction(a.get("email") or "Signed In").setEnabled(False)
        parts = []
        if b.get("plan") in ("monthly", "yearly"):
            parts.append(f"{b['plan'].capitalize()} Plan")
        left = _credits_left(b)
        if left is not None:
            parts.append(f"{left:,} Credits")
        if parts:
            m.addAction(", ".join(parts)).setEnabled(False)
        m.addSeparator()
        m.addAction("Buy Credits", lambda: webbrowser.open(f"{SITE}/pricing/"))
        if b.get("referral"):
            m.addAction("Refer a Friend", self._refer)
        m.addAction("Account", lambda: webbrowser.open(f"{SITE}/account/"))
        m.addAction("Leave a Review", self._review)
        m.addSeparator()
        m.addAction("Sign Out", self._sign)

    def _refer(self):
        telemetry.track("refer_friend")
        webbrowser.open(f"{SITE}/account/#refer")

    def _review(self):
        telemetry.track("leave_review")
        webbrowser.open(ANKIWEB_PAGE)

    def _sign(self):
        if account().get("token"):
            telemetry.track("sign_out")
            sign_out()
            self.balance = None
            self._refresh()
        else:
            # kept on the window: Qt only holds a weak reference to the
            # timer's slot, so an unreferenced SignIn would never poll
            self._signin = SignIn(self.owner, self._signed_in)
            self._signin.start()

    def _signed_in(self):
        try:
            self._refresh()
            self._load_balance()
        except RuntimeError:          # the panel was closed meanwhile
            pass

    # --- go, or close -------------------------------------------------------
    def _press(self):
        if not self.lecture:
            self.owner._open_pdf()
        elif not account().get("token") and not self.guest:
            self._sign()
        elif self.short:
            left = _credits_left(self.balance or {}) or 0
            telemetry.track("buy_credits", need=self.need, left=left)
            webbrowser.open(f"{SITE}/pricing/?need={self.need - left}")
        else:
            s, chosen = self._gather(), self.slides()
            if self.guest:
                chosen = chosen[:self.guest_left]
            # ticks are for one run, so what is remembered is never "picked"
            run = dict(s, scope="all" if self.make == "quiz" else self.scope)
            self._leave(s)
            self.start.emit(run, chosen)

    def _gather(self) -> dict:
        s = {k: c.currentData() for k, c in self.combos.items()}
        s["density"] = self._picked(self.density_btns, "balanced")
        s["skip_admin"] = self.skip_admin.isChecked()
        s["custom"] = self.custom.toPlainText().strip()[:1000]
        s["use_notes"] = self.notes.isChecked()
        s["scope"] = (self.saved.get("scope") if self.make == "quiz"
                      else "empty" if self.scope == "picked" else self.scope)
        s["show_more"] = not self.more.isHidden()
        s["make"] = self.make
        s["card_style"] = self._picked(self.card_btns, "complete")
        s["quiz_style"] = self.quiz_style.currentData()
        s["quiz_count"] = self.quiz_count.value()
        return s

    def _leave(self, s: dict):
        save_settings({**settings(), **s})
        try:
            QApplication.instance().applicationStateChanged.disconnect(self._app_state)
        except (TypeError, RuntimeError):
            pass

    def keyPressEvent(self, e):
        # Esc closes the panel, not the whole window
        if e.key() == Qt.Key.Key_Escape:
            self.close_panel()
        else:
            super().keyPressEvent(e)

    def close_panel(self):
        self._leave(self._gather())
        self.closed.emit()


def _close_icon(c: dict):
    pm = QPixmap(24, 24)
    pm.setDevicePixelRatio(2)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(QColor(c["icon"]), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(QPointF(2.5, 2.5), QPointF(9.5, 9.5))
    p.drawLine(QPointF(9.5, 2.5), QPointF(2.5, 9.5))
    p.end()
    return QIcon(pm)


# ------------------------------------------------------------------ the run

class Run:
    """Prepare slides, then send them in batches; apply each batch's boxes."""

    def __init__(self, dlg, pages: list, s: dict, notes_text: str, on_page_boxes, on_finish, on_page_cards=None):
        self.dlg, self.pages, self.s = dlg, pages, s
        # "atomic" makes text cloze cards (paid) instead of occlusion boxes; slides the
        # card writer says are better tested by location come back in self.occlude
        self.atomic = s.get("make") == "atomic"
        if self.atomic:
            # the card style is a few words of instruction ahead of the student's own
            style = dict((v, t) for v, _n, t in CARD_STYLES).get(s.get("card_style"), "")
            if style:
                s = {**s, "custom": (style + "\n" + (s.get("custom") or "")).strip()[:1000]}
                self.s = s
        self.quiz = s.get("make") == "quiz"
        self.quiz_url = None
        self.on_page_cards = on_page_cards
        self.occlude: list = []
        self.notes = notes_text
        self.on_page_boxes, self.on_finish = on_page_boxes, on_finish
        self.token = account().get("token")
        self.cancelled = False
        self.made = self.dropped = self.done_slides = 0
        self.prepared = []

    # ---- one continuous bar
    # The run is planned as a timeline of steps (getting slides ready, the server's
    # first look at the lecture, each batch) weighted by how long each usually takes.
    # While a step waits on the server the bar keeps creeping toward that step's end,
    # slowing as it gets close, and jumps there when the answer arrives.

    def _headline(self) -> str:
        n = len(self.pages)
        slides = "this slide" if n == 1 else f"{n} slides"
        if self.quiz:
            return f"Writing {int(self.s.get('quiz_count') or 20)} questions"
        if self.atomic:
            return f"Writing cards for {slides}"
        if self.s.get("_followup"):
            return "Placing boxes on the figure slides"
        return f"Placing boxes on {slides}"

    def _plan(self):
        t, n = timing(), len(self.pages)
        self._t = t
        prep = t["prep_slide"] * n
        if self.quiz:
            work = t["quiz_question"] * int(self.s.get("quiz_count") or 20)
        else:
            per = t["card_slide"] if self.atomic else t["box_slide"]
            size = 6
            work = sum(t["batch_base"] + per * min(size, n - i) for i in range(0, n, size))
        # the server skips its read of the whole lecture for a run of 3 slides or fewer
        self._start_s = 1.5 if n <= 3 else t["start"]
        total = prep + self._start_s + work
        self._span = 1000 / total if total > 0 else 0
        self._prep_end = prep * self._span
        self._at = 0.0             # where the bar is
        self._step = None          # (from, to, started, expected seconds) while waiting

    def _wait(self, seconds: float):
        """Start a server step expected to take about `seconds`."""
        self._step = (self._at, min(self._at + seconds * self._span, 1000), time.time(), max(seconds, 1.0))

    def _arrived(self) -> float:
        """The current server step is done: jump to its end; return how long it took."""
        if not self._step:
            return 0.0
        a, b, started, _ = self._step
        self._step = None
        self._at = b
        self.progress.setValue(int(b))
        return time.time() - started

    def _tick(self):
        if not self._step:
            return
        import math
        a, b, started, expected = self._step
        # about 80% of the way at the expected time, then ever slower; never reaches the end
        x = (time.time() - started) / expected
        self.progress.setValue(int(a + (b - a) * (1 - math.exp(-1.6 * x)) * 0.97))

    def start(self):
        self._plan()
        self.progress = QProgressDialog(self._headline(), "Cancel", 0, 1000, self.dlg)
        self.progress.setWindowTitle("Generate")
        self.progress.setWindowModality(Qt.WindowModality.WindowModal)
        self.progress.setMinimumDuration(0)
        self.progress.canceled.connect(self._cancel)
        self.progress.setValue(0)
        self._ticker = QTimer(self.progress)
        self._ticker.timeout.connect(self._tick)
        self._ticker.start(100)
        # same guard as the Auto window: a modal progress window hidden behind the PDF
        # Occlusion window would block every click while a run is going
        def keep_in_front(state, p=self.progress):
            try:
                if p.isVisible() and state == Qt.ApplicationState.ApplicationActive:
                    p.raise_()
                    p.activateWindow()
            except RuntimeError:   # the window is already gone
                pass
        QApplication.instance().applicationStateChanged.connect(keep_in_front)
        self._keep_progress_in_front = keep_in_front
        # Slides are rendered one per event-loop tick, and their text recognition
        # (a separate process per slide, ~0.5 s each on a Mac) runs on four workers
        # in parallel; slides are finished in order as their recognition comes back.
        from concurrent.futures import ThreadPoolExecutor
        self._pool = ThreadPoolExecutor(max_workers=4) if ocr.available() else None
        self._images, self._reads = [], []
        self._rendered = 0
        QTimer.singleShot(0, self._prepare)

    def _prepare(self):
        from . import vision
        if self.cancelled:
            if self._pool:
                self._pool.shutdown(wait=False, cancel_futures=True)
            return self._finish()
        n = len(self.pages)
        if self._rendered < n:
            gidx, path, local, image = self.pages[self._rendered]
            if callable(image):
                image = image()
            self._images.append(image)
            self._reads.append(self._pool.submit(read_picture_text, QImage(image)) if self._pool else None)
            self._rendered += 1
        # finish every slide whose recognition is back, in order
        while len(self.prepared) < self._rendered:
            k = len(self.prepared)
            fut = self._reads[k]
            if fut is not None and not fut.done():
                break
            gidx, path, local, _img = self.pages[k]
            image = self._images[k]
            try:
                lines = slide_lines(path, local, self.dlg._render_scale, image,
                                    read=fut.result() if fut is not None else [])
            except Exception:       # noqa: BLE001 - a slide that can't be read is skipped
                lines = []
            units = vision.units_for_slide(lines)
            payload = (atomic_payload(local + 1, image, lines) if (self.atomic or self.quiz)
                       else vision.slide_payload(local + 1, image, units))
            self.prepared.append((gidx, local, image, lines, payload, units))
            self._at = self._prep_end * len(self.prepared) / n
            self.progress.setValue(int(self._at))
        if len(self.prepared) < n:
            # keep rendering at full speed; only wait (briefly) when everything left is recognition
            QTimer.singleShot(0 if self._rendered < n else 30, self._prepare)
            return
        if self._pool:
            self._pool.shutdown(wait=False)
        self._start_job()

    def _start_job(self):
        self._wait(self._start_s)
        doc =self.dlg._doc_for_page(self.pages[0][0])
        lecture = doc.get("lecture", "")
        whole = document_payload(self.dlg, doc, self.prepared, self.notes if self.s.get("use_notes") else "")
        body = {"slides": len(self.prepared), "lecture": lecture, "doc": whole,
                "settings": {k: self.s[k] for k in SENT}}
        if self.quiz:
            body["kind"] = "quiz"
            # so the server can check the balance covers the questions asked for
            body["settings"]["count"] = int(self.s.get("quiz_count") or 20)
        # the server reads the whole document before the first batch
        in_background(lambda: call("/v1/jobs", body, self.token, 300), self._job_started)

    def _cancel(self):
        self.cancelled = True

    def _job_started(self, res, err):
        took = self._arrived()
        if not err and len(self.pages) > 3:
            learn_timing("start", took)
        if err:
            telemetry.track("auto_occlude_error", stage="start", status=getattr(err, "status", 0),
                            message=str(err)[:200])
            self.progress.close()
            if isinstance(err, ServerError) and err.data.get("sign_in"):
                showWarning(f"{err}. Open Generate again to sign in.", parent=self.dlg, title="PDF Occlusion")
            elif isinstance(err, ServerError) and err.status == 402:
                showWarning(f"{err}. Get more on the pricing page.",
                            parent=self.dlg, title="PDF Occlusion")
                webbrowser.open(f"{SITE}/pricing/")
            elif isinstance(err, ServerError) and err.status == 401:
                sign_out()
                self.dlg.sync_sign_in()
                showWarning("Your sign-in has expired. Sign in again from Generate.",
                            parent=self.dlg, title="PDF Occlusion")
            else:
                showWarning(str(err), parent=self.dlg, title="PDF Occlusion")
            return self.on_finish(self.made, self.dropped, self.done_slides, False)
        self.job, self.batch = res["job"], int(res.get("batch_size") or 6)
        if self.quiz:
            return self._make_quiz()
        self.queue = [self.prepared[i:i + self.batch] for i in range(0, len(self.prepared), self.batch)]
        self._next()

    def _next(self, attempt: int = 0):
        if self.cancelled or not self.queue:
            return self._finish()
        chunk = self.queue[0]
        body = {"slides": [{k: v for k, v in c[4].items() if not k.startswith("_")} for c in chunk],
                "settings": {k: self.s[k] for k in SENT}}
        if self.s.get("use_notes") and self.notes:
            body["notes"] = self.notes

        per_key = "card_slide" if self.atomic else "box_slide"
        if attempt == 0:
            self._wait(self._t["batch_base"] + self._t[per_key] * len(chunk))

        def done(res, err):
            if err:
                retry = isinstance(err, ServerError) and err.status in (0, 502, 503) and attempt < 2
                if retry and not self.cancelled:
                    # the bar keeps creeping during the retry
                    QTimer.singleShot(3000 * (attempt + 1), lambda: self._next(attempt + 1))
                    return
                telemetry.track("auto_occlude_error", stage="batch", status=getattr(err, "status", 0),
                                message=str(err)[:200])
                self.progress.close()
                showWarning(f"Auto-occlude stopped: {err}\n\nBoxes made so far are kept.",
                            parent=self.dlg, title="PDF Occlusion")
                return self.on_finish(self.made, self.dropped, self.done_slides, False)
            took = self._arrived()
            if attempt == 0:
                learn_timing(per_key, (took - self._t["batch_base"]) / len(chunk))
            self.queue.pop(0)
            pages = res.get("pages") or {}
            if self.atomic:
                wanted = {int(n) for n in (res.get("occlude") or []) if str(n).isdigit()}
                for gidx, local, _image, _lines, _payload, _units in chunk:
                    if self.on_page_cards:
                        self.on_page_cards(gidx, pages.get(str(local + 1)) or [], self)
                    if local + 1 in wanted:
                        self.occlude.append(gidx)
            else:
                for gidx, local, image, _lines, payload, units in chunk:
                    plan = pages.get(str(local + 1)) or pages.get(f"p{local + 1}") or {}
                    self.on_page_boxes(gidx, units, image, payload["_scale"], plan, self)
            self.done_slides += len(chunk)
            self._next()
        route = "atomic" if self.atomic else "batch"
        in_background(lambda: call(f"/v1/jobs/{self.job}/{route}", body, self.token, 300), done)

    def _make_quiz(self):
        """A quiz is written from the whole lecture in one request, then opened in the browser."""
        count = int(self.s.get("quiz_count") or 20)
        self._wait(self._t["quiz_question"] * count)
        body ={"slides": [{k: v for k, v in c[4].items() if not k.startswith("_")} for c in self.prepared[:100]],
                "settings": {"style": self.s.get("quiz_style") or "step1",
                             "count": int(self.s.get("quiz_count") or 20),
                             "custom": self.s.get("custom") or ""}}

        def done(res, err):
            took = self._arrived()
            if not err:
                learn_timing("quiz_question", took / count)
            if err:
                telemetry.track("auto_occlude_error", stage="quiz", status=getattr(err, "status", 0),
                                message=str(err)[:200])
                self.progress.close()
                showWarning(f"The quiz could not be made: {err}", parent=self.dlg, title="PDF Occlusion")
                return self.on_finish(self.made, self.dropped, self.done_slides, False)
            self.quiz_url = res.get("url")
            self.made = int(res.get("n_questions") or 0)
            self.done_slides = len(self.prepared)
            self._finish()
        in_background(lambda: call(f"/v1/jobs/{self.job}/quiz", body, self.token, 900), done)

    def _finish(self):
        try:
            QApplication.instance().applicationStateChanged.disconnect(self._keep_progress_in_front)
        except (AttributeError, TypeError, RuntimeError):
            pass
        complete = not self.cancelled    # closing the progress window emits canceled
        self._step = None
        if getattr(self, "_ticker", None):
            self._ticker.stop()
        self.progress.close()
        self.on_finish(self.made, self.dropped, self.done_slides, complete)
