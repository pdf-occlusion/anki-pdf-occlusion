"""Cards boxed on the website (pdf-occlusion.com/make/), brought into Anki.

A PDF boxed in the browser on an iPad or phone waits on the PDF Occlusion
server as a "web deck". When this computer is signed in, the add-on asks for
waiting decks shortly after the profile opens, every 15 minutes, and when the
PDF Occlusion window opens. Each one is downloaded to
user_files/web/<id>/, its cards are made with the same code as Create All
Cards (occlusion cards from the boxes, on slides with any text written onto
them, and cloze cards), and a normal session is saved for it, so everything
can be edited later in the PDF Occlusion window (it shows up under Open,
like any PDF).
The server is then told, and deletes its copy of the PDFs and boxes.

Building only happens at a quiet moment: on the deck list or a deck's
overview, never during review and never while the PDF Occlusion window is
open (a check started by opening the window builds once it closes). Network
work runs off the main thread, collection writes on it.

user_files/web/imported.json records every deck already built, so a deck is
never built twice even when telling the server fails: then only the "done"
call is retried.
"""
import json
import math
import os
import re
import time
from typing import Optional

from aqt import mw

from . import session_store
from . import telemetry

_DIR = os.path.join(os.path.dirname(__file__), "user_files", "web")
_IMPORTED = os.path.join(_DIR, "imported.json")
_QUIET_STATES = ("deckBrowser", "overview")
_MAX_PER_CHECK = 5
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

window_open = False     # set by __init__ around the PDF Occlusion window
_running = False        # one check at a time
_ready: list = []       # downloaded decks waiting for a quiet moment


# ------------------------------------------------------------------ records

def _load_imported() -> dict:
    try:
        with open(_IMPORTED, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_imported(data: dict) -> bool:
    try:
        os.makedirs(_DIR, exist_ok=True)
        tmp = _IMPORTED + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, _IMPORTED)
        return True
    except OSError:
        return False


def _mark(deck_id: str, **fields) -> None:
    data = _load_imported()
    rec = data.get(deck_id) or {}
    rec.update(fields)
    data[deck_id] = rec
    _save_imported(data)


def _file_name(name: str, fallback: str) -> str:
    """A plain file name from what the browser sent: no folders, no oddities."""
    base = os.path.basename(str(name or "").replace("\\", "/")).strip()
    base = re.sub(r"[\x00-\x1f<>:\"|?*]+", "", base).strip(". ")
    if not base:
        base = fallback
    if not base.lower().endswith(".pdf"):
        base += ".pdf"
    return base[:120]


# ------------------------------------------------------------------ checks

def _token() -> str:
    from .auto_occlude import account
    return account().get("token") or ""


def quiet() -> bool:
    return (not window_open and mw is not None and mw.col is not None
            and getattr(mw, "state", "") in _QUIET_STATES)


def check(reason: str = "") -> None:
    """Ask the server for waiting decks, download them, build at a quiet moment."""
    global _running
    token = _token()
    if _running or not token or mw is None or mw.col is None:
        return
    _running = True
    from .auto_occlude import in_background
    in_background(lambda: _fetch(token), _fetched)


def _fetch(token: str) -> list:
    """Off the main thread. Returns [(kind, deck, info)]: kind "build" for a
    deck to make (info = its downloaded files), "done" for one already made
    whose done call didn't go through, "error" for one that didn't download."""
    from .auto_occlude import call
    listing = call("/v1/web/decks", token=token, timeout=30)
    waiting = [d for d in (listing.get("decks") or [])
               if d.get("status") == "waiting" and _SAFE_ID.match(str(d.get("id") or ""))]
    imported = _load_imported()
    out = []
    for d in waiting[:_MAX_PER_CHECK]:
        did = d["id"]
        if did in imported:
            out.append(("done", d, imported[did]))
            continue
        try:
            out.append(_download(did, token))
        except Exception as e:      # noqa: BLE001 - the others still come in
            out.append(("error", d, {"message": str(e)[:200],
                                     "status": getattr(e, "status", None)}))
    return out


def _download(did: str, token: str) -> tuple:
    from .auto_occlude import call, download
    full = call(f"/v1/web/decks/{did}", token=token, timeout=30)
    folder = os.path.join(_DIR, did)
    slides = os.path.join(folder, _file_name(full.get("pdf_name"), "slides.pdf"))
    download(f"/v1/web/decks/{did}/file/slides", slides, token=token, timeout=300)
    notes = ""
    if full.get("notes_name"):
        notes = os.path.join(folder, _file_name(full.get("notes_name"), "notes.pdf"))
        if notes == slides:
            notes = os.path.join(folder, "notes-" + os.path.basename(slides))
        download(f"/v1/web/decks/{did}/file/notes", notes, token=token, timeout=300)
    return ("build", full, {"slides": slides, "notes": notes})


def _fetched(res, err) -> None:
    global _running
    _running = False
    if err is not None:
        telemetry.track("web_inbox_error", step="fetch",
                        status=getattr(err, "status", None), message=str(err)[:200])
        return
    for kind, deck, rec in res or []:
        if kind == "done":
            _send_done(deck["id"], rec)
        elif kind == "error":
            telemetry.track("web_inbox_error", step="download", **rec)
        elif not any(r[1].get("id") == deck.get("id") for r in _ready):
            _ready.append((kind, deck, rec))
    build_ready()


def forget() -> None:
    """Profile closing: what was downloaded for it is not for the next one."""
    _ready.clear()


def build_ready() -> None:
    """Build every downloaded deck, if now is a quiet moment."""
    if not _ready or not quiet():
        return
    made, decks = 0, 0
    while _ready:
        _kind, deck, paths = _ready.pop(0)
        if deck["id"] in _load_imported():
            continue        # built by an earlier pass
        try:
            res = _build(deck, paths)
        except Exception as e:      # noqa: BLE001 - reported, never fatal
            telemetry.track("web_inbox_error", step="build", message=str(e)[:200])
            continue
        made += res["created"] + res["updated"]
        decks += 1
        _send_done(deck["id"], _load_imported().get(deck["id"]) or {})
    if decks:
        from aqt.utils import tooltip
        if mw.state in _QUIET_STATES:
            mw.reset()
        tooltip(f"Added {made} card{'s' if made != 1 else ''} from the website."
                if made else "Added a deck from the website.", period=5000)


# ------------------------------------------------------------------ building

def _cfg() -> dict:
    return mw.addonManager.getConfig(__name__.split(".")[0]) or {}


# What a web deck may hold, checked again here (the server already did): the
# same caps the server and the website's deck file (assets/make/apkg.js) use.
_MAX_BOXES = 500            # per slide
_MAX_ID = 64
_MAX_NOTE = 5000
_MAX_LABEL = 200
_MAX_ANNOTS = 200           # per slide
_MAX_ANNOT_TEXT = 5000
_MAX_CLOZE = 200            # per slide
_MAX_CROPS = 50             # per slide
_MAX_CLOZE_TEXT = 20000
_MAX_CLOZE_EXTRA = 5000
_HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _text(v, cap: int) -> str:
    return v[:cap] if isinstance(v, str) else ""


def _by_page(raw, page_count: int) -> list:
    """[(local page, value)] of a {"<page>": value} dict, for pages the PDF
    has, in page order."""
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if str(k).isdigit() and int(k) < page_count:
                out[int(k)] = v
    return sorted(out.items())


def _clean_boxes(raw, page_count: int) -> dict:
    """The browser's boxes as the PDF Occlusion window keeps them: exactly
    the dict its canvas writes (occlusion_canvas._Box.to_dict), so the cards
    come out as Create All Cards makes them, and opening this deck in the
    window and creating again finds every card unchanged."""
    out = {}
    for page, lst in _by_page(raw, page_count):
        if not isinstance(lst, list):
            continue
        boxes = []
        for b in lst[:_MAX_BOXES]:
            if not isinstance(b, dict):
                continue
            x, y, w, h = (_num(b.get(c)) for c in ("x", "y", "w", "h"))
            if None in (x, y, w, h) or not (w > 0 and h > 0):
                continue
            if max(abs(x), abs(y), w, h) > 1e6:
                continue
            g = b.get("group")
            gid = (int(g) if isinstance(g, (int, float)) and not isinstance(g, bool)
                   and float(g).is_integer() and abs(g) <= 2 ** 53 - 1 else None)
            uid = b.get("group_uid")
            box = {"x": int(x), "y": int(y), "w": int(w), "h": int(h),
                   "group": gid,
                   "group_uid": ((uid[:_MAX_ID] if isinstance(uid, str) and uid else f"gid{gid}")
                                 if gid is not None else None),
                   "shape": "ellipse" if b.get("shape") == "ellipse" else "rect",
                   "mode": b["mode"] if b.get("mode") in ("ao", "oa") else None,
                   "note": _text(b.get("note"), _MAX_NOTE),
                   "id": _text(b.get("id"), _MAX_ID) or f"w{len(boxes)}"}
            # only rotated and labelled boxes carry these keys, as in to_dict
            angle = _num(b.get("angle"))
            if angle and round(angle, 3):
                box["angle"] = round(angle, 3)
            label = _text(b.get("label"), _MAX_LABEL)
            if label:
                box["label"] = label
            boxes.append(box)
        if boxes:
            out[str(page)] = boxes
    return out


def _clean_modes(raw, page_count: int) -> dict:
    return {str(page): m for page, m in _by_page(raw, page_count) if m in ("ao", "oa")}


def _clean_annotations(raw, page_count: int) -> dict:
    """Text written onto slides, in the canvas's format. Blank ones are
    dropped, as the window drops them."""
    out = {}
    for page, lst in _by_page(raw, page_count):
        if not isinstance(lst, list):
            continue
        kept = []
        for a in lst[:_MAX_ANNOTS]:
            if not isinstance(a, dict):
                continue
            text = _text(a.get("text"), _MAX_ANNOT_TEXT)
            x, y, w, h = (_num(a.get(c)) for c in ("x", "y", "w", "h"))
            if not text.strip() or None in (x, y, w, h) or not (w > 0 and h > 0):
                continue
            if max(abs(x), abs(y), w, h) > 1e6:
                continue
            color = a.get("color")
            entry = {"id": _text(a.get("id"), _MAX_ID) or f"a{page}-{len(kept)}",
                     "x": int(x), "y": int(y), "w": int(w), "h": int(h),
                     "text": text,
                     "auto": a.get("auto") is True, "bold": a.get("bold") is True,
                     "color": color if isinstance(color, str) and _HEX_COLOR.match(color) else "#141414",
                     "bg": a.get("bg") is not False}
            size = _num(a.get("size"))
            if size is not None and 0 < size <= 2000:
                entry["size"] = int(size) if size.is_integer() else size
            kept.append(entry)
        if kept:
            out[str(page)] = kept
    return out


def _clean_crops(raw, page_count: int) -> dict:
    """The parts of a slide its cards are cropped to."""
    out = {}
    for page, lst in _by_page(raw, page_count):
        if not isinstance(lst, list):
            continue
        kept = []
        for c in lst[:_MAX_CROPS]:
            if not isinstance(c, dict):
                continue
            x, y, w, h = (_num(c.get(f)) for f in "xywh")
            if None in (x, y, w, h) or not (w > 0 and h > 0):
                continue
            if max(abs(x), abs(y), w, h) > 1e6:
                continue
            kept.append({"x": int(x), "y": int(y), "w": int(w), "h": int(h)})
        if kept:
            out[str(page)] = kept
    return out


def _clean_cloze(raw, page_count: int) -> dict:
    """Cloze cards in cloze_dialog's record format, not yet in Anki."""
    out = {}
    for page, lst in _by_page(raw, page_count):
        if not isinstance(lst, list):
            continue
        kept = []
        for c in lst[:_MAX_CLOZE]:
            if not isinstance(c, dict) or not isinstance(c.get("text"), str) or not c["text"].strip():
                continue
            card = {"uid": _text(c.get("uid"), _MAX_ID) or f"c{page}-{len(kept)}",
                         "nid": None,
                         "text": c["text"][:_MAX_CLOZE_TEXT],
                         "extra": _text(c.get("extra"), _MAX_CLOZE_EXTRA),
                         "slide": c["slide"] if isinstance(c.get("slide"), bool) else True,
                         "page": page}
            # a front and back card: text is the front
            if isinstance(c.get("back"), str):
                card["back"] = c["back"][:_MAX_CLOZE_TEXT]
            kept.append(card)
        if kept:
            out[str(page)] = kept
    return out


class _Slides:
    """The PDF's slides as the window shows them (with_annotations, as its
    _page_image), each rendered only when it is reached, so a long lecture
    never sits in memory all at once."""

    def __init__(self, path: str, scale: float):
        from .pdf_renderer import LazyPages
        self._lazy = LazyPages([path], scale, keep=2)
        self.annots: dict = {}
        self._last = (None, None)

    def __len__(self) -> int:
        return len(self._lazy)

    def image(self, i: int):
        if self._last[0] != i:
            from .occlusion_canvas import with_annotations
            self._last = (i, with_annotations(self._lazy[i], self.annots.get(str(i))))
        return self._last[1]

    def get(self, i, default=None):
        """create_cloze_notes's page_images."""
        return self.image(i) if isinstance(i, int) and 0 <= i < len(self) else default

    def close(self) -> None:
        self._last = (None, None)
        self._lazy.close()


class _Pages:
    """(local index, slide image, boxes) for create_occlusion_notes."""

    def __init__(self, slides: _Slides, boxes: dict):
        self._slides = slides
        self._items = sorted((int(k), v) for k, v in boxes.items())

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self):
        for i, v in self._items:
            yield (i, self._slides.image(i), v)


def _build(deck: dict, paths: dict) -> dict:
    """Make one web deck's cards and save its session, the way the PDF
    Occlusion window's Create All Cards does (_create_cards and
    _create_notes there). Main thread."""
    from . import pdf_hosting

    cfg = _cfg()
    did = deck["id"]
    scale = float(deck.get("render_scale") or 2.0)
    title = str(deck.get("title") or "").strip()[:200]
    deck_name = (str(deck.get("deck") or "").strip() or title or "PDF Occlusion")[:200]
    slides, notes = paths["slides"], paths.get("notes") or ""

    pages = _Slides(slides, scale)
    try:
        page_count = len(pages)
        boxes = _clean_boxes(deck.get("boxes"), page_count)
        modes = _clean_modes(deck.get("page_modes"), page_count)
        annots = _clean_annotations(deck.get("annotations"), page_count)
        cloze = _clean_cloze(deck.get("cloze_cards"), page_count)
        crops = _clean_crops(deck.get("crops"), page_count)
        pages.annots = annots
        res = _make_cards(cfg, deck_name, title, slides, notes, pages, boxes, modes, cloze, crops)
    finally:
        pages.close()

    # the record first: from here on this deck is never built again
    _mark(did, built_at=int(time.time()), created=res["created"],
          updated=res["updated"], pdf=slides, done=False)
    session_store.save(slides, {
        "lecture": title,
        "notes_pdf": notes,
        "boxes": boxes,
        "page_modes": modes,
        "annotations": annots,
        "crops": crops,
        "note_map": res["note_map"],
        "image_map": res["image_map"],
        "cloze_cards": res["cloze_cards"],
        "cloze_stale": [],
        "render_scale": scale,
        "page_count": page_count,
        "deck": deck_name,
    })
    hosting, links = res["hosting"], res["links"]
    if hosting and hosting.get("git_push"):
        urls = [u for u in links.values() if u and pdf_hosting.is_url(u)]
        if urls:
            mw.taskman.run_in_background(lambda: pdf_hosting.push(hosting, urls, mw.pm.name or ""),
                                         lambda fut: None)
    telemetry.track("web_deck_imported", cards=res["created"] + res["updated"],
                    pages=len(set(boxes) | set(cloze)), error=bool(res["failed"]))
    from aqt.utils import showWarning
    if res["no_cloze_type"]:
        showWarning(
            "No cloze note type found in this collection, so the cloze "
            "cards were skipped.\n\nAdd Anki's stock “Cloze” note type "
            "(Tools → Manage Note Types → Add) and create again.")
    if res["failed"]:
        showWarning(
            f"Some cards from “{title or deck_name}” couldn't be made "
            f"({res['failed']}).\n\nOpen it from Open in the PDF Occlusion window "
            "and choose Create to finish.", title="PDF Occlusion")
    return {"created": res["created"], "updated": res["updated"]}


def _make_cards(cfg, deck_name, title, slides, notes, pages, boxes, modes, cloze, crops=None) -> dict:
    from . import pdf_hosting
    from .card_builder import (cloze_note_type, create_cloze_notes,
                               create_occlusion_notes, ensure_note_type)

    # in page order, as the window lists them
    cloze_list = [dict(c) for k in sorted(cloze, key=int) for c in cloze[k]]
    out = {"created": 0, "updated": 0, "note_map": {}, "image_map": {},
           "cloze_cards": {k: [dict(c) for c in v] for k, v in cloze.items()},
           "failed": "", "no_cloze_type": False, "hosting": None, "links": {}}

    # only when there are boxes: a cloze-only deck shouldn't plant the
    # occlusion note type in a collection that has never used it
    note_type = ensure_note_type(mw.col, cfg.get("note_type_name", "PDF Occlusion")) if boxes else None
    cloze_type = cloze_note_type(mw.col)
    if cloze_type is None and any("back" not in c for c in cloze_list):
        out["no_cloze_type"] = True
    deck_id = mw.col.decks.id(deck_name)

    links = {slides: slides, notes: notes}
    hosting = pdf_hosting.settings(cfg.get("pdf_hosting"))
    if hosting and boxes:
        for loc in (slides, notes):
            if loc:
                try:
                    links[loc] = pdf_hosting.publish(loc, hosting)
                except OSError:
                    links[loc] = loc
    out["hosting"], out["links"] = hosting, links

    page_count = len(pages)
    occlusion = _Pages(pages, boxes)
    try:
        mw.progress.start(label="PDF Occlusion: Adding Cards from the Website",
                          max=max(1, len(occlusion)))
    except Exception:       # noqa: BLE001 - progress is best-effort
        pass
    try:
        def on_progress(done, total):
            try:
                mw.progress.update(value=done)
            except Exception:   # noqa: BLE001
                pass
            return True
        if boxes:
            res = create_occlusion_notes(
                mw.col, deck_id, note_type, occlusion,
                mask_color=tuple(cfg.get("mask_color", [120, 120, 120])),
                mask_opacity=int(cfg.get("mask_opacity", 255)),
                highlight_color=tuple(cfg.get("highlight_color", [131, 110, 170])),
                lecture_name=title,
                total_slides=page_count,
                slides_pdf=links.get(slides, slides),
                notes_pdf=links.get(notes, notes),
                default_mode=_default_mode(cfg),
                page_modes=modes,
                crops=crops,
                on_progress=on_progress,
            )
            out["note_map"], out["image_map"] = res["note_map"], res["image_map"]
            out["created"] += res["created"]
            out["updated"] += res["updated"]
        if cloze_list:
            def caption_for(local):
                label = f"Slide {local + 1}/{page_count}"
                lecture = (title or "").strip()
                return f"{lecture} · {label}" if lecture else label

            cres = create_cloze_notes(
                mw.col, deck_id, cloze_type, cloze_list,
                page_images=pages,
                image_map=out["image_map"],
                caption_for=caption_for,
            )
            out["image_map"] = cres["image_map"]
            nids = {c["uid"]: c["nid"] for c in cres["cards"]}
            for lst in out["cloze_cards"].values():
                for c in lst:
                    c["nid"] = nids.get(c["uid"], c["nid"])
            out["created"] += cres["created"]
            out["updated"] += cres["updated"]
    except Exception as e:      # noqa: BLE001
        # cards made before the error are kept, and the session lets
        # Create All Cards finish the rest without making them twice
        if hasattr(e, "partial_maps"):
            out["note_map"], out["image_map"] = e.partial_maps
        out["failed"] = str(e)[:200]
        if not out["note_map"] and not any(c["nid"] for lst in out["cloze_cards"].values() for c in lst):
            raise
    finally:
        try:
            mw.progress.finish()
        except Exception:   # noqa: BLE001
            pass
    return out


def _default_mode(cfg: dict) -> str:
    """The window's _default_mode: the config value; slides override it."""
    mode = cfg.get("occlusion_mode", "ao")
    return mode if mode in ("ao", "oa") else "ao"


def _send_done(deck_id: str, rec: dict) -> None:
    token = _token()
    if not token:
        return
    from .auto_occlude import call, in_background

    body = {"created": int(rec.get("created") or 0), "updated": int(rec.get("updated") or 0)}

    def done(_res, err):
        if err is None:
            _mark(deck_id, done=True)
        else:
            telemetry.track("web_inbox_error", step="done",
                            status=getattr(err, "status", None), message=str(err)[:200])
    in_background(lambda: call(f"/v1/web/decks/{deck_id}/done", body, token=token, timeout=30), done)
