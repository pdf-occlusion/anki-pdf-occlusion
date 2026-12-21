"""Cards boxed on the website (pdf-occlusion.com/make/), brought into Anki.

A PDF boxed in the browser on an iPad or phone waits on the PDF Occlusion
server as a "web deck". When this computer is signed in, the add-on asks for
waiting decks shortly after the profile opens, every 15 minutes, and when the
PDF Occlusion window opens. Each one is downloaded to
user_files/web/<id>/, its cards are made with the same code as Create All
Cards, and a normal session is saved for it, so the boxes can be edited
later in the PDF Occlusion window (it shows up under Open, like any PDF).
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
import os
import re
import time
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


class _Pages:
    """(local index, slide image, boxes) for create_occlusion_notes, each
    slide rendered only when it is reached, so a long lecture never sits in
    memory all at once."""

    def __init__(self, path: str, scale: float, boxes: dict):
        from .pdf_renderer import LazyPages
        self._lazy = LazyPages([path], scale, keep=2)
        n = len(self._lazy)
        self._items = []
        for k, v in sorted(boxes.items(), key=lambda kv: int(kv[0])):
            i = int(k)
            if v and 0 <= i < n:
                self._items.append((i, v))
        self.page_count = n

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self):
        for i, v in self._items:
            yield (i, self._lazy[i], v)

    def close(self) -> None:
        self._lazy.close()


def _clean_boxes(raw) -> dict:
    """The browser's boxes, checked: numbers where numbers belong, rect only."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, lst in raw.items():
        if not str(k).isdigit() or not isinstance(lst, list):
            continue
        boxes = []
        for b in lst:
            if not isinstance(b, dict):
                continue
            try:
                x, y, w, h = (float(b[c]) for c in ("x", "y", "w", "h"))
            except (KeyError, TypeError, ValueError):
                continue
            if w <= 0 or h <= 0:
                continue
            g = b.get("group")
            gid = int(g) if isinstance(g, (int, float)) and not isinstance(g, bool) else None
            # the same dict the canvas writes (ints, mode and note keys), so
            # opening this deck in the PDF Occlusion window and creating again
            # finds every card unchanged instead of rewriting them all
            box = {"x": int(x), "y": int(y), "w": int(w), "h": int(h),
                   "group": gid,
                   "group_uid": (str(b.get("group_uid") or f"gid{gid}")[:64]
                                 if gid is not None else None),
                   "shape": "rect", "mode": None, "note": "",
                   "id": str(b.get("id") or "")[:64] or f"w{len(boxes)}"}
            boxes.append(box)
        if boxes:
            out[str(int(k))] = boxes
    return out


def _build(deck: dict, paths: dict) -> dict:
    """Make one web deck's cards and save its session. Main thread."""
    from . import pdf_hosting
    from .card_builder import create_occlusion_notes, ensure_note_type

    cfg = _cfg()
    did = deck["id"]
    scale = float(deck.get("render_scale") or 2.0)
    boxes = _clean_boxes(deck.get("boxes"))
    modes = {str(k): v for k, v in (deck.get("page_modes") or {}).items()
             if v in ("ao", "oa") and str(k) in boxes}
    title = str(deck.get("title") or "").strip()[:200]
    deck_name = (str(deck.get("deck") or "").strip() or title or "PDF Occlusion")[:200]
    slides, notes = paths["slides"], paths.get("notes") or ""

    note_type = ensure_note_type(mw.col, cfg.get("note_type_name", "PDF Occlusion"))
    deck_id = mw.col.decks.id(deck_name)

    links = {slides: slides, notes: notes}
    hosting = pdf_hosting.settings(cfg.get("pdf_hosting"))
    if hosting:
        for loc in (slides, notes):
            if loc:
                try:
                    links[loc] = pdf_hosting.publish(loc, hosting)
                except OSError:
                    links[loc] = loc

    pages = _Pages(slides, scale, boxes)
    page_count = pages.page_count
    note_map, image_map, created, updated, failed = {}, {}, 0, 0, ""
    try:
        mw.progress.start(label="PDF Occlusion: Adding Cards from the Website",
                          max=max(1, len(pages)))
    except Exception:       # noqa: BLE001 - progress is best-effort
        pass
    try:
        def on_progress(done, total):
            try:
                mw.progress.update(value=done)
            except Exception:   # noqa: BLE001
                pass
            return True
        res = create_occlusion_notes(
            mw.col, deck_id, note_type, pages,
            mask_color=tuple(cfg.get("mask_color", [120, 120, 120])),
            mask_opacity=int(cfg.get("mask_opacity", 255)),
            highlight_color=tuple(cfg.get("highlight_color", [131, 110, 170])),
            lecture_name=title,
            total_slides=page_count,
            slides_pdf=links.get(slides, slides),
            notes_pdf=links.get(notes, notes) if notes else "",
            default_mode=cfg.get("occlusion_mode", "ao"),
            page_modes=modes,
            on_progress=on_progress,
        )
        note_map, image_map = res["note_map"], res["image_map"]
        created, updated = res["created"], res["updated"]
    except Exception as e:      # noqa: BLE001
        # cards made before the error are kept, and the session below lets
        # Create All Cards finish the rest without making them twice
        note_map, image_map = getattr(e, "partial_maps", ({}, {}))
        failed = str(e)[:200]
        if not note_map:
            raise
    finally:
        pages.close()
        try:
            mw.progress.finish()
        except Exception:   # noqa: BLE001
            pass

    # the record first: from here on this deck is never built again
    _mark(did, built_at=int(time.time()), created=created, updated=updated,
          pdf=slides, done=False)
    session_store.save(slides, {
        "lecture": title,
        "notes_pdf": notes,
        "boxes": boxes,
        "page_modes": modes,
        "annotations": {},
        "note_map": note_map,
        "image_map": image_map,
        "cloze_cards": {},
        "cloze_stale": [],
        "render_scale": scale,
        "page_count": page_count,
        "deck": deck_name,
    })
    if hosting and hosting.get("git_push"):
        urls = [u for u in links.values() if u and pdf_hosting.is_url(u)]
        if urls:
            mw.taskman.run_in_background(lambda: pdf_hosting.push(hosting, urls),
                                         lambda fut: None)
    telemetry.track("web_deck_imported", cards=created + updated,
                    pages=len(boxes), error=bool(failed))
    if failed:
        from aqt.utils import showWarning
        showWarning(
            f"Some cards from “{title or deck_name}” couldn't be made "
            f"({failed}).\n\nOpen it from Open in the PDF Occlusion window "
            "and choose Create to finish.", title="PDF Occlusion")
    return {"created": created, "updated": updated}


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
