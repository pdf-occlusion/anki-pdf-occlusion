import os
import re
from typing import Sequence

from .pdf_renderer import ensure_vendor_on_path

ensure_vendor_on_path()

from aqt import mw, gui_hooks
from aqt.qt import QAction, QDesktopServices, QTimer, QUrl
from aqt.editor import Editor


def _get_config():
    return mw.addonManager.getConfig(__name__) or {}


def open_pdf_occlusion(editor: Editor = None, origin: str = ""):
    from .pdf_occlusion_dialog import PDFOcclusionDialog
    from . import telemetry
    telemetry.track("dialog_open", origin=origin or ("editor" if editor is not None else "menu"))
    # From the Browse/Add editor: if the current note is one of ours, open
    # its session directly and focus the slide + box behind that card.
    note_id = None
    if editor is not None:
        note = getattr(editor, "note", None)
        if note is not None and getattr(note, "id", None):
            note_id = note.id
    from . import web_inbox
    web_inbox.window_open = True
    web_inbox.check("window")       # builds once the window has closed
    _check_for_update()
    try:
        dlg = PDFOcclusionDialog(mw, editor=editor, note_id=note_id)
        dlg.exec()
    finally:
        web_inbox.window_open = False
        _at_quiet_moment()


# ── Tools menu entry ──────────────────────────────────────────────────────────
action = QAction("PDF Occlusion", mw)
action.triggered.connect(lambda: open_pdf_occlusion())
mw.form.menuTools.addAction(action)


# ── One-time upgrade prompt after add-on updates ──────────────────────────────
#
# Card templates/CSS are stored in the user's collection, not in the add-on,
# so updating the add-on does NOT touch existing cards. Bump TEMPLATE_VERSION
# whenever the templates/CSS change in a way existing users should receive;
# on the next profile load they get a one-time offer to apply it. Declining
# is fine too — templates are refreshed anyway the next time cards are
# created (ensure_note_type runs then).
# Markers live in user_files/ (preserved across add-on updates) rather than in
# config, so config.json defaults stay live. TEMPLATE_VERSION is NOT used to
# decide whether the templates need updating — _notetype_is_current() asks the
# note type itself. It only scopes a decline to one release.

# v7: Notes / Slides are links, so a published PDF's URL opens on mobile;
#     buttons that can't open anything there are hidden
# v6: unclamp the mask overlay — AnkiMobile caps bare <img> at 95% of its
#     container, which squeezed every mask ~5% horizontally on iOS
# v5: explicit object-fit on the mask overlay (AnkiMobile alignment)
# v4: Notes / Slides buttons + the two PDF-path fields behind them
# v3: Remarks field renamed to Notes; v2: flicker-free reveal
TEMPLATE_VERSION = 8

# Bumped when already-written media files need rewriting, as opposed to the
# card templates. Unlike a template change this needs no permission and can't
# be declined — it repairs files that are simply wrong.
# v2: re-register those files through col.media — v1 wrote them directly,
#     which left Anki's media DB holding the old checksums, so they were
#     never marked dirty and never reached AnkiWeb or the phone
# v1: viewBox on mask SVGs so AnkiMobile scales them to the slide
MEDIA_VERSION = 2


def _marker_file(name: str) -> str:
    d = os.path.join(os.path.dirname(__file__), "user_files")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, name)


def _seen_version(marker: str) -> int:
    try:
        with open(_marker_file(marker)) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def _record_version(marker: str, value: int) -> None:
    try:
        with open(_marker_file(marker), "w") as f:
            f.write(str(value))
    except OSError:
        pass


def _notetype_is_current(nt) -> bool:
    """Does the note type already hold what ensure_note_type would write?

    Asking the note type rather than a version marker is the point. A marker
    only records that we *asked*: it gets written whether the user accepts,
    declines, or the update throws, so a fix that never landed looks applied
    and is skipped forever. Comparing the real templates means a declined or
    failed upgrade is simply noticed again next launch.
    """
    from .card_builder import DOC_FIELDS, _CSS, _front_tmpl, _back_tmpl

    names = {f["name"] for f in nt["flds"]}
    if "Remarks" in names:          # pre-v3 field name, renamed on upgrade
        return False
    if nt.get("css") != _CSS:
        return False
    # Someone who declined the one-time full sync has no document fields and
    # gets templates without the buttons — for them that IS up to date, so
    # compare against the same thing ensure_note_type would write for them.
    docs = all(f in names for f in DOC_FIELDS)
    qfmt, afmt = _front_tmpl(docs), _back_tmpl(docs)
    return all(t.get("qfmt") == qfmt and t.get("afmt") == afmt
               for t in nt["tmpls"])


def _maybe_offer_template_upgrade() -> None:
    from aqt.utils import askUser
    from .card_builder import ensure_note_type, find_own_note_type, is_own_note_type

    if not mw.col:
        return
    cfg = _get_config()
    name = cfg.get("note_type_name", "PDF Occlusion")
    nt = (find_own_note_type(mw.col, name)
          or mw.col.models.by_name("PDF Image Occlusion"))
    if nt is None:
        return  # no cards yet — ensure_note_type runs when the first is made
    if not is_own_note_type(nt):
        return  # someone else's note type by that name — not ours to update
    if _notetype_is_current(nt):
        return  # already applied, by us or by an earlier run

    # Only the decline is remembered, and only for this release: enough to
    # avoid nagging every startup, without burying the fix for good.
    if _seen_version("declined_version") >= TEMPLATE_VERSION:
        return

    if askUser(
        "PDF Occlusion's card templates were updated.\n\n"
        "The Notes and Slides buttons now also appear on the front of each "
        "card, under the caption.\n\n"
        "Update your existing cards now?\n"
        "(if your cards predate the Notes/Slides buttons this also adds two "
        "fields to the note type, so Anki will ask for a one-time full sync)",
        title="PDF Occlusion",
    ):
        ensure_note_type(mw.col, name)
        mw.reset()
    else:
        _record_version("declined_version", TEMPLATE_VERSION)


def _migrate_media() -> None:
    """Repair mask files written by older versions.

    Runs before the template prompt so that if the user accepts it, the CSS
    and the files it depends on land together. Rewriting media only queues
    the files for upload — it can't push them — so the user is told to sync
    rather than left wondering why their phone hasn't changed.
    """
    from aqt.utils import tooltip
    from .card_builder import repair_mask_media

    seen = _seen_version("media_version")
    if not mw.col or seen >= MEDIA_VERSION:
        return
    # Progress is best-effort — a failure to show it must not stop the repair.
    try:
        mw.progress.start(label="PDF Occlusion: Repairing Masks")
    except Exception:
        pass
    try:
        # A collection already through v1 has correct files on disk but stale
        # media-DB entries, so those need rewriting too.
        res = repair_mask_media(mw.col, reregister=seen >= 1)
    except Exception:
        return  # leave the marker unset so the next launch retries
    finally:
        try:
            mw.progress.finish()
        except Exception:
            pass
    _record_version("media_version", MEDIA_VERSION)

    if res["registered"]:
        msg = (f"PDF Occlusion repaired {res['registered']} mask files — "
               f"sync to update your other devices.")
        if res["failed"]:
            msg += f" ({res['failed']} could not be rewritten.)"
        tooltip(msg, period=6000)


# ── Updates and the Auto-occlude announcement ─────────────────────────────────
#
# On every start the add-on says hello to the PDF Occlusion server (see
# telemetry.py), which answers with the newest release. An add-on installed
# from AnkiWeb that is older installs the update straight away through Anki's
# own updater, once per release, and Anki asks for a restart.

_deferred_update = None     # a hello reply whose update waits for a quiet moment
_last_update_check = 0.0
_UPDATE_EVERY_S = 3 * 3600
_UPDATE_MIN_GAP_S = 30 * 60


def _quiet() -> bool:
    """Nothing the user is in the middle of: the deck list or an overview,
    with the PDF Occlusion window closed."""
    from . import web_inbox
    return web_inbox.quiet()


def _check_for_update(force: bool = False) -> None:
    """Say hello now (at most every 30 minutes unless forced); an update the
    reply announces installs at the next quiet moment."""
    import time
    from . import telemetry
    global _last_update_check
    now = time.time()
    if not force and now - _last_update_check < _UPDATE_MIN_GAP_S:
        return
    _last_update_check = now
    telemetry.flush(on_reply=_after_hello)


def _install_result(log) -> tuple:
    """(result, error text) from Anki's updater log. result is "ok",
    "install_error", "download_error", "no_log" or "unknown"; the classes
    are matched by name so older Anki versions work too."""
    if not log:
        return "no_log", ""
    entries = [e for e in log if isinstance(e, (tuple, list)) and len(e) == 2]
    for _id, entry in entries:
        kind = type(entry).__name__
        if kind == "InstallError":
            return "install_error", str(getattr(entry, "errmsg", ""))[:300]
        if kind == "DownloadError":
            code = getattr(entry, "status_code", None)
            exc = getattr(entry, "exception", None)
            return "download_error", (f"HTTP {code}" if code is not None else repr(exc))[:300]
    if any(type(e).__name__ == "InstallOk" for _i, e in entries):
        return "ok", ""
    return "unknown", repr(log)[:300]


_deferred_message = None


def _server_message(reply) -> None:
    """A message set on the server (ADDON_MESSAGE): shown once per computer,
    at a quiet moment, so news reaches people without a new release."""
    global _deferred_message
    import re
    import webbrowser
    from aqt.qt import QIcon, QMessageBox
    from . import telemetry

    m = (reply or {}).get("message")
    if not isinstance(m, dict) or not m.get("text"):
        return
    mid = re.sub(r"[^\w.-]", "", str(m.get("id") or ""))[:40]
    if not mid or not mw.col or _seen_version(f"message_{mid}"):
        return
    if not _quiet():
        _deferred_message = reply
        return
    _deferred_message = None
    _record_version(f"message_{mid}", 1)
    box = QMessageBox(mw)
    box.setWindowTitle("PDF Occlusion")
    box.setText(str(m.get("title") or "PDF Occlusion"))
    box.setInformativeText(str(m["text"]))
    box.setIconPixmap(QIcon(os.path.join(os.path.dirname(__file__), "logo.svg")).pixmap(56, 56))
    url = str(m.get("url") or "")
    go = box.addButton(str(m["button"]), QMessageBox.ButtonRole.AcceptRole) \
        if m.get("button") and url.startswith("https://") else None
    box.addButton("Not Now" if go else "OK", QMessageBox.ButtonRole.RejectRole)
    telemetry.track("message_shown", id=mid)
    box.exec()
    try:
        clicked = go is not None and box.clickedButton() is go
    except RuntimeError:    # Anki closed with the message still open
        return
    telemetry.track("message_choice", id=mid, clicked=clicked)
    if clicked:
        webbrowser.open(url)


def _after_hello(reply) -> None:
    from . import telemetry
    from .version import VERSION
    global _deferred_update

    _server_message(reply)

    latest = (reply or {}).get("latest_version")
    addon_id = telemetry.addon_dir_id()
    if not latest or not addon_id or not telemetry.older(VERSION, latest):
        return
    marker = f"update_tried_{latest}"
    if _seen_version(marker):
        return
    if not _quiet():
        # not mid-review or with the PDF Occlusion window open
        _deferred_update = reply
        return
    _deferred_update = None
    import sys
    if sys.platform.startswith("win") and "pypdfium2_raw" in sys.modules:
        # pdfium is loaded, and if it was loaded from inside the add-on folder
        # Windows won't let the updater replace it: try again next start
        return
    _record_version(marker, 1)
    telemetry.track("update_started", to=latest)

    def done(log) -> None:
        result, error = _install_result(log)
        telemetry.track("update_finished", to=latest, ok=result == "ok",
                        result=result, error=error)
        telemetry.flush()
        if log:
            from aqt.addons import show_log_to_user
            show_log_to_user(mw, log)

    try:
        from aqt.addons import install_or_update_addon
        install_or_update_addon(mw, mw.addonManager, addon_id, done)
    except ImportError:     # older Anki: its own update prompt instead
        from aqt.addons import check_and_prompt_for_updates
        check_and_prompt_for_updates(mw, mw.addonManager, done, requested_by_user=True)


# Bump to show the announcement again for something new.
ANNOUNCEMENT = 5


def _announce() -> None:
    import webbrowser
    from aqt.qt import QMessageBox
    from . import telemetry
    from .auto_occlude import ANKIWEB_PAGE, SITE

    if not mw.col or _seen_version("announcement") >= ANNOUNCEMENT:
        return
    _record_version("announcement", ANNOUNCEMENT)
    box = QMessageBox(mw)
    box.setWindowTitle("PDF Occlusion")
    box.setText("PDF Occlusion Updated")
    box.setInformativeText(
        "New: select words on a slide and drag them to make a cloze or a "
        "front and back card.\n\n"
        "You can also right-click a slide to crop its cards to one area, and "
        "Generate now opens beside your slides.\n\n"
        "If PDF Occlusion has helped you, please consider reviewing it on AnkiWeb."
    )
    from aqt.qt import QIcon
    box.setIconPixmap(QIcon(os.path.join(os.path.dirname(__file__), "logo.svg")).pixmap(56, 56))
    review_btn = box.addButton("Leave a Review", QMessageBox.ButtonRole.AcceptRole)
    web_btn = box.addButton("Open PDF Occlusion Web", QMessageBox.ButtonRole.ActionRole)
    box.addButton("Not Now", QMessageBox.ButtonRole.RejectRole)
    telemetry.track("announcement_shown", n=ANNOUNCEMENT)
    box.exec()
    try:
        clicked = box.clickedButton()
    except RuntimeError:    # Anki closed with the message still open
        return
    choice = "review" if clicked is review_btn else "web" if clicked is web_btn else "not_now"
    telemetry.track("announcement_choice", n=ANNOUNCEMENT, choice=choice,
                    opened=choice != "not_now")
    if choice == "review":
        telemetry.track("leave_review", origin="announcement")
        webbrowser.open(ANKIWEB_PAGE)
    elif choice == "web":
        webbrowser.open(f"{SITE}/make/")


# ── Studying, counted once a day ─────────────────────────────────────────────
#
# One event per finished day: how many reviews of PDF Occlusion cards there
# were that day, and on how many cards. Days with none send nothing. Up to a
# week is caught up after a break; the last day sent is kept in user_files.

def _own_note_type_ids(col) -> list:
    from .card_builder import _carries_our_mark, is_own_note_type
    name = _get_config().get("note_type_name", "PDF Occlusion")
    ids = []
    for nt in col.models.all():
        if is_own_note_type(nt) and (_carries_our_mark(nt)
                                     or nt["name"] in (name, "PDF Image Occlusion")):
            ids.append(int(nt["id"]))
    return ids


def _report_reviews() -> None:
    import datetime
    from . import telemetry

    col = mw.col
    if not col:
        return
    today = datetime.date.today()
    yesterday = today - datetime.timedelta(days=1)
    try:
        with open(_marker_file("reviews_day")) as f:
            last = datetime.date.fromisoformat(f.read().strip())
    except (OSError, ValueError):
        last = yesterday - datetime.timedelta(days=1)   # first run: yesterday only
    day = max(last + datetime.timedelta(days=1), today - datetime.timedelta(days=7))
    if day > yesterday:
        return
    try:
        mids = _own_note_type_ids(col)
        while day <= yesterday:
            if mids:
                start = datetime.datetime.combine(day, datetime.time())
                lo = int(start.timestamp() * 1000)
                hi = int((start + datetime.timedelta(days=1)).timestamp() * 1000)
                q = ("SELECT count(), count(DISTINCT r.cid) FROM revlog r "
                     "JOIN cards c ON c.id = r.cid JOIN notes n ON n.id = c.nid "
                     f"WHERE n.mid IN ({','.join(str(m) for m in mids)}) "
                     "AND r.id >= ? AND r.id < ? AND r.ease > 0")
                reviews, cards = col.db.first(q, lo, hi) or (0, 0)
                if reviews:
                    telemetry.track("reviews_day", day=day.isoformat(),
                                    reviews=int(reviews), cards=int(cards))
            day += datetime.timedelta(days=1)
    except Exception:       # noqa: BLE001 - statistics must never get in the way
        return
    try:
        with open(_marker_file("reviews_day"), "w") as f:
            f.write(yesterday.isoformat())
    except OSError:
        pass


# ── While Anki is open ────────────────────────────────────────────────────────
#
# Every 15 minutes: cards waiting on the website. Every 3 hours: the update
# check and the daily review count, so an Anki left open for days still gets
# updates. Updates and web cards both wait for a quiet moment.

_tick_timer = None
_ticks = 0
_TICK_MS = 15 * 60 * 1000


def _tick() -> None:
    global _ticks
    from . import web_inbox
    _ticks += 1
    web_inbox.check("timer")
    if _ticks % (_UPDATE_EVERY_S // (_TICK_MS // 1000)) == 0:
        _check_for_update(force=True)
        _report_reviews()


def _at_quiet_moment() -> None:
    """The window closed or the deck list came back: do what was waiting."""
    from . import web_inbox
    if not _quiet():
        return
    web_inbox.build_ready()
    if _deferred_update is not None:
        _after_hello(_deferred_update)
    elif _deferred_message is not None:
        _server_message(_deferred_message)


def _on_state_did_change(new_state, _old_state) -> None:
    if new_state in ("deckBrowser", "overview"):
        QTimer.singleShot(0, _at_quiet_moment)


def _forget_unused_pdfs() -> None:
    """With pdf_hosting on, take down PDFs whose cards have been deleted."""
    from . import pdf_hosting
    hosting = pdf_hosting.settings(_get_config().get("pdf_hosting"))
    if not hosting or not hosting["git_push"] or not mw.col or not mw.col.db:
        return
    if not mw.col.db.scalar("select 1 from notes limit 1"):
        return      # an empty collection is a new or a broken one
    used = pdf_hosting.used_names(mw.col.db.list(
        "select flds from notes where instr(flds, ?)", hosting["base_url"]),
        hosting["base_url"])
    profile = mw.pm.name or ""

    def on_done(fut):
        try:
            fut.result()
        except Exception as e:      # tried again with the next push
            print(f"PDF Occlusion: unused PDFs not removed: {e}")

    mw.taskman.run_in_background(
        lambda: pdf_hosting.forget_unused(hosting, profile, used), on_done)


def _on_profile_did_open() -> None:
    from . import telemetry, web_inbox
    global _tick_timer, _ticks, _last_update_check
    import time

    _migrate_media()
    _maybe_offer_template_upgrade()
    telemetry.track("anki_open")
    _last_update_check = time.time()
    telemetry.flush(on_reply=_after_hello)
    QTimer.singleShot(2500, _announce)
    QTimer.singleShot(8000, lambda: web_inbox.check("open"))
    QTimer.singleShot(20000, _report_reviews)
    QTimer.singleShot(15000, _forget_unused_pdfs)      # after the sync on opening
    if _tick_timer is None:
        _tick_timer = QTimer(mw)
        _tick_timer.timeout.connect(_tick)
    _ticks = 0
    _tick_timer.start(_TICK_MS)


def _on_profile_will_close() -> None:
    from . import telemetry, web_inbox
    global _deferred_update
    if _tick_timer is not None:
        _tick_timer.stop()
    web_inbox.forget()
    _deferred_update = None
    telemetry.track("anki_close")
    telemetry.save()


gui_hooks.profile_did_open.append(_on_profile_did_open)
gui_hooks.profile_will_close.append(_on_profile_will_close)
gui_hooks.state_did_change.append(_on_state_did_change)


# ── Editor toolbar button ─────────────────────────────────────────────────────
def _add_editor_button(buttons: list, editor: Editor) -> None:
    if not _get_config().get("add_editor_button", True):
        return
    icon_path = os.path.join(os.path.dirname(__file__), "icon.svg")
    btn = editor.addButton(
        icon=icon_path,
        cmd="pdf_occlusion",
        func=lambda ed: open_pdf_occlusion(editor=ed),
        tip="PDF Occlusion (Ctrl+Shift+P)",
        keys="ctrl+shift+p",
    )
    # Anki inverts editor icons in night mode, which would turn the purple
    # icon green; an inline !important filter outranks that rule for this one
    btn = btn.replace('<img class="topbut"', '<img class="topbut" style="filter:none !important"', 1)
    buttons.append(btn)


gui_hooks.editor_did_init_buttons.append(_add_editor_button)


# ── Notes / Slides buttons on the card ────────────────────────────────────────
#
# The card templates only send back which document was asked for; the
# location itself lives in the note's "Slides PDF" / "Notes PDF" field and is
# read here, so nothing the webview says decides what gets opened. A URL
# opens this machine's copy in the hosting folder when there is one (offline,
# in the PDF viewer, as a path would), else the browser. Works in the reviewer,
# the browser preview and the card-layout preview — each supplies a different
# bridge context, hence the three ways of reaching the note below.

def _note_from_context(context):
    card = getattr(context, "card", None)
    if callable(card):          # Previewer.card() is a method
        try:
            card = card()
        except Exception:
            card = None
    # only the reviewer itself: a card-layout screen opened from Browse mid
    # review has no card of its own, and falling back there opened the PDF
    # of the card under review rather than the one being edited
    if card is None and mw.reviewer is not None and context is mw.reviewer:
        card = mw.reviewer.card
    if card is not None:
        try:
            return card.note()
        except Exception:
            return None
    return getattr(context, "note", None)  # card layout


def _open_linked_pdf(kind: str, context) -> None:
    from aqt.utils import showWarning
    from . import pdf_hosting
    from .card_builder import DOC_FIELD_BY_KIND, pdf_path_in

    field = DOC_FIELD_BY_KIND.get(kind)
    note = _note_from_context(context)
    if not field or note is None:
        return
    label = "lecture notes" if kind == "notes" else "slides"
    path = pdf_path_in(note[field]) if field in note else ""
    if pdf_hosting.is_url(path):
        hosting = pdf_hosting.settings(_get_config().get("pdf_hosting"))
        local = pdf_hosting.local_copy(path, hosting)
        QDesktopServices.openUrl(QUrl.fromLocalFile(local) if local else QUrl(path))
        return
    if not path:
        showWarning(
            f"No {label} PDF is attached to this card.\n\n"
            "Open the PDF Occlusion window, load the deck this card came "
            "from, attach the PDF and click Create All Cards."
        )
        return
    if os.path.splitext(path)[1].lower() != ".pdf":
        showWarning(f"This card's {label} link is not a PDF:\n{path}")
        return
    if not os.path.exists(path):
        showWarning(
            f"The {label} PDF can no longer be found:\n{path}\n\n"
            "It was moved or renamed. Re-attach it in the PDF Occlusion "
            "window and click Create All Cards to update these cards."
        )
        return
    QDesktopServices.openUrl(QUrl.fromLocalFile(path))


def _on_js_message(handled, message: str, context):
    from .card_builder import JS_PREFIX

    if not isinstance(message, str) or not message.startswith(JS_PREFIX):
        return handled
    _open_linked_pdf(message[len(JS_PREFIX):], context)
    return (True, None)


gui_hooks.webview_did_receive_js_message.append(_on_js_message)


# ── "Show All" from the keyboard while reviewing ──────────────────────────────
#
# The back of a card carries a Show All button that swaps the answer mask for
# an empty one, revealing the whole slide. Reaching for it with the mouse in
# the middle of a review is the slow part, so a key presses the button itself
# rather than reimplementing it — one behaviour, defined in the template.
#
# The key is appended to the reviewer's own shortcut list. Anki lets the last
# entry win, so a key that Anki already uses would be taken over rather than
# clash; the default is one it doesn't.

_SHOW_ALL_JS = """(function(){
  var b = document.getElementById('io-toggle-btn');
  if (b) b.click();
})();"""


def _toggle_show_all() -> None:
    reviewer = getattr(mw, "reviewer", None)
    # Only on the back: the front has no such button, and revealing the
    # slide there would be answering the card for you.
    if mw.state != "review" or reviewer is None or reviewer.state != "answer":
        return
    reviewer.web.eval(_SHOW_ALL_JS)


def _add_show_all_shortcut(state: str, shortcuts: list) -> None:
    if state != "review":
        return
    key = str(_get_config().get("show_all_shortcut", "g") or "").strip()
    if key:
        shortcuts.append((key, _toggle_show_all))


gui_hooks.state_shortcuts_will_change.append(_add_show_all_shortcut)


# ── Auto-cleanup media when our notes are deleted ─────────────────────────────
#
# Strategy:
#   1. notes_will_be_deleted fires BEFORE deletion — we read each note's fields
#      and collect the pdf_occ_* filenames it references.
#   2. We defer the cleanup with QTimer.singleShot so it runs after Anki has
#      committed the deletion to the DB. The hook can fire on a worker thread
#      (Browse and the reviewer delete through a CollectionOp), where a timer
#      never fires, so the timer is started from the main thread.
#   3. For each candidate file we do a fast collection search; if no remaining
#      note references it, it goes to Anki's media trash. Not deleted outright:
#      Edit > Undo can bring the notes back, and Check Media > Restore Deleted
#      then brings their pictures back too.
#
# This handles the shared-image case correctly: if slide 5 produced 3 cards
# they all reference the same pdf_occ_xxx.png — the file is only deleted once
# the last card for that slide is gone.

_FNAME_RE = re.compile(r'pdf_occ_[0-9a-f]+\.[a-z]+')
_pending: set[str] = set()


def _on_notes_will_be_deleted(col, ids: Sequence) -> None:
    cfg = _get_config()
    note_type_name = cfg.get("note_type_name", "PDF Occlusion")
    # "PDF Image Occlusion" was the note type name before the add-on was
    # renamed — keep matching it so cleanup still works for older cards.
    from .card_builder import find_own_note_type
    nt_ids = {
        nt["id"]
        for name in {note_type_name, "PDF Image Occlusion"}
        if (nt := col.models.by_name(name))
    }
    try:    # ours under another name too (renamed by another add-on)
        own = find_own_note_type(col, note_type_name)
        if own:
            nt_ids.add(own["id"])
    except Exception:
        pass
    if not nt_ids:
        return

    candidates: set[str] = set()
    for nid in ids:
        try:
            note = col.get_note(nid)
            if note.mid not in nt_ids:
                continue
            for val in note.fields:
                candidates.update(_FNAME_RE.findall(val))
        except Exception:
            pass

    if candidates:
        _pending.update(candidates)
        mw.taskman.run_on_main(lambda: QTimer.singleShot(500, _do_cleanup))


def _do_cleanup() -> None:
    if not _pending or not mw.col:
        return

    to_delete = set()

    for fname in list(_pending):
        # Search the whole collection for any note still containing this filename.
        # find_notes() does a full-text search across all fields.
        try:
            still_used = bool(mw.col.find_notes(fname))
        except Exception:
            still_used = True  # be safe — don't delete if unsure

        if not still_used:
            to_delete.add(fname)

    if to_delete:
        try:
            mw.col.media.trash_files(sorted(to_delete))
        except Exception:
            pass  # left for Check Media

    _pending.difference_update(to_delete)


try:
    import anki.hooks as _anki_hooks
    _anki_hooks.notes_will_be_deleted.append(_on_notes_will_be_deleted)
except AttributeError:
    pass  # hook unavailable in this Anki build; media cleanup via Check Media instead


# ── Whole-slide review: the switch on the deck screen ─────────────────────────
#
# On a deck that has PDF Occlusion cards due, the deck screen shows a two-way
# switch. Each side is a small moving picture of what it does: "One card" shows
# a single box lighting up, "Whole slide" shows every box on a slide uncovering
# in turn. Picking a side starts that kind of review; the choice is remembered
# and highlighted next time. One card is the default.

_SWITCH_CSS = """
<style>
#pdfocc-mode{display:flex;gap:2px;width:max-content;margin:18px auto 4px;padding:3px;
  border-radius:10px;background:#e8e8ed}
#pdfocc-mode button{all:unset;cursor:pointer;width:132px;padding:9px 0 7px;border-radius:8px;
  border:1px solid transparent;text-align:center;font-size:13px;color:var(--fg, inherit);
  transition:background-color .15s ease,border-color .15s ease}
#pdfocc-mode button:hover{background:rgba(0,0,0,.05)}
#pdfocc-mode button.on{background:#fff;border-color:#d6d6dc}
.nightMode #pdfocc-mode{background:#3a3a3d}
.nightMode #pdfocc-mode button:hover{background:rgba(255,255,255,.07)}
.nightMode #pdfocc-mode button.on{background:#636366;border-color:#6e6e73}
.nightMode #pdfocc-mode .m{fill:#a1a1a6}
#pdfocc-mode svg{display:block;margin:0 auto 6px;width:72px;height:44px}
#pdfocc-mode .s{fill:none;stroke:currentColor;stroke-width:1.4;opacity:.75}
#pdfocc-mode .m{fill:#7c7c80}
#pdfocc-mode .one .t{fill:#6e5aa8;animation:pdfocc-pulse 2.2s ease-in-out infinite}
#pdfocc-mode .all .m{animation:pdfocc-uncover 3.6s ease-in-out infinite}
#pdfocc-mode .all .m:nth-of-type(2){animation-delay:.6s}
#pdfocc-mode .all .m:nth-of-type(3){animation-delay:1.2s}
#pdfocc-mode .all .m:nth-of-type(4){animation-delay:1.8s}
@keyframes pdfocc-pulse{0%,100%{opacity:1}50%{opacity:.35}}
@keyframes pdfocc-uncover{0%,10%{opacity:1}30%,80%{opacity:0}100%{opacity:1}}
</style>"""

_SWITCH_HTML = """
<div id="pdfocc-mode">
  <button class="one%(one_on)s" onclick="pycmd('pdfocc_mode:one')">
    <svg viewBox="0 0 72 44"><rect class="s" x="4" y="4" width="64" height="36" rx="3"/>
      <rect class="m" x="12" y="12" width="20" height="6"/><rect class="t" x="12" y="24" width="28" height="6"/>
      <rect class="m" x="44" y="12" width="16" height="6"/></svg>One Card</button>
  <button class="all%(all_on)s" onclick="pycmd('pdfocc_mode:slide')">
    <svg viewBox="0 0 72 44"><rect class="s" x="4" y="4" width="64" height="36" rx="3"/>
      <rect class="m" x="12" y="12" width="20" height="6"/><rect class="m" x="12" y="24" width="28" height="6"/>
      <rect class="m" x="44" y="12" width="16" height="6"/><rect class="m" x="44" y="24" width="16" height="6"/></svg>Whole Slide</button>
</div>"""


def _occlusion_due(deck_name: str) -> list:
    try:
        from .whole_slide import due_card_ids
        return due_card_ids(mw.col, deck_name)
    except Exception:       # noqa: BLE001 - never break the deck screen
        return []


def _add_mode_switch(overview, content) -> None:
    try:
        name = mw.col.decks.current()["name"]
    except Exception:       # noqa: BLE001
        return
    if not _occlusion_due(name):
        return
    slide = _get_config().get("review_mode") == "slide"
    content.table += _SWITCH_CSS + _SWITCH_HTML % {"one_on": "" if slide else " on", "all_on": " on" if slide else ""}


def _on_mode_message(handled, message: str, context):
    if not isinstance(message, str) or not message.startswith("pdfocc_mode:"):
        return handled
    mode = message.split(":", 1)[1]
    cfg = _get_config()
    cfg["review_mode"] = "slide" if mode == "slide" else "one"
    mw.addonManager.writeConfig(__name__, cfg)
    if mode == "slide":
        from .whole_slide import SlideReview
        cids = _occlusion_due(mw.col.decks.current()["name"])
        if cids:
            SlideReview(mw, cids).exec()
        mw.moveToState("overview")
    else:
        mw.moveToState("review")
    return (True, None)


gui_hooks.overview_will_render_content.append(_add_mode_switch)
gui_hooks.webview_did_receive_js_message.append(_on_mode_message)
