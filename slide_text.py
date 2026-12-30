"""Selecting a slide's words, and what a selection becomes on a text card.

A slide's lines are lists of words, each (text, x0, y0, x1, y1) in image px,
as auto_occlude._group_lines gives them. A selection is a list of
(line, word) indexes in reading order. The website's
assets/make/slidetext.js is the same code; keep the two in step.
"""
import re

_CLOZE = re.compile(r"\{\{c\d+::(.*?)(?:::[^}]*)?\}\}", re.DOTALL)
_BULLET = re.compile(r"^[^\w\s()\[\]\"'“‘+±<>=≤≥~$#&@%/\\]+$|^o$")
_END = ",.;:!?"


def _dist(w: tuple, x: float, y: float) -> tuple:
    dx = max(w[1] - x, 0, x - w[3])
    dy = max(w[2] - y, 0, y - w[4])
    # a line is kept to well past its end; the smaller of two words under the
    # pointer wins (a word broken over two lines has one tall box)
    return dx + 3 * dy, (w[3] - w[1]) * (w[4] - w[2])


def nearest(lines: list, x: float, y: float):
    """The (line, word) closest to a point, or None on a slide with no text."""
    best = None
    for li, line in enumerate(lines):
        for wi, w in enumerate(line):
            d = _dist(w, x, y)
            if best is None or d < best[0]:
                best = (d, (li, wi))
    return best[1] if best else None


def word_at(lines: list, x: float, y: float, slack: float = 3.0):
    """The word under a point, or None."""
    hit = nearest(lines, x, y)
    if hit is None:
        return None
    return hit if _dist(lines[hit[0]][hit[1]], x, y)[0] <= slack else None


def _span(line: list) -> tuple:
    return (min(w[1] for w in line), min(w[2] for w in line),
            max(w[3] for w in line), max(w[4] for w in line))


def between(lines: list, a: tuple, b: tuple) -> list:
    """Every word from a to b, as a reader would drag over them. Lines are
    taken by where they are, and only in the columns the two ends are in, so
    a drag down one column leaves the other alone."""
    if a[0] == b[0]:
        lo, hi = sorted((a[1], b[1]))
        return [(a[0], i) for i in range(lo, hi + 1)]
    sa, sb = _span(lines[a[0]]), _span(lines[b[0]])
    ma, mb = (sa[1] + sa[3]) / 2, (sb[1] + sb[3]) / 2
    row = abs(ma - mb) < min(sa[3] - sa[1], sb[3] - sb[1]) / 2
    if (sa[0] > sb[0]) if row else (ma > mb):
        a, b, sa, sb, ma, mb = b, a, sb, sa, mb, ma
    x0, x1 = min(sa[0], sb[0]), max(sa[2], sb[2])
    mids = []
    for li, line in enumerate(lines):
        if li in (a[0], b[0]):
            continue
        s = _span(line)
        m = (s[1] + s[3]) / 2
        if row:
            if abs(m - ma) < (sa[3] - sa[1]) / 2 and sa[2] <= s[0] and s[2] <= sb[0]:
                mids.append((s[0], li))
        elif ma < m < mb and s[0] <= x1 and s[2] >= x0:
            mids.append((m, li))
    out = [(a[0], i) for i in range(a[1], len(lines[a[0]]))]
    for _m, li in sorted(mids):
        out += [(li, i) for i in range(len(lines[li]))]
    return out + [(b[0], i) for i in range(0, b[1] + 1)]


def highlight(lines: list, sel: list) -> list:
    """One (x0, y0, x1, y1) per line of a selection."""
    by_line: dict = {}
    for li, wi in sel:
        by_line.setdefault(li, []).append(lines[li][wi])
    out = []
    for words in by_line.values():
        x0, y0, x1, y1 = _span(words)
        pad = (y1 - y0) * 0.18
        out.append((x0 - pad, y0 - pad, x1 + pad, y1 + pad))
    return out


def _body(line: list) -> int:
    """Where a line's words start: 1 past a bullet."""
    return 1 if len(line) > 1 and _BULLET.match(line[0][0]) else 0


def _continues(prev: list, line: list) -> bool:
    """Does `line` carry on the sentence of the line above it?"""
    if _body(line) or not line[0][0][:1].islower():
        return False
    p, s = _span(prev), _span(line)
    h = max(p[3] - p[1], s[3] - s[1])
    return -0.5 * h < s[1] - p[3] < 1.3 * h and s[0] <= p[2] and s[2] >= p[0]


def sentence(lines: list, sel: list) -> tuple:
    """(text, start, end): the whole of the lines a selection is on, wrapped
    lines rejoined and bullets left out, and where the selection is in it."""
    ids: list = []
    for li, _wi in sel:
        if li not in ids:
            ids.append(li)
    while ids[0] > 0 and _continues(lines[ids[0] - 1], lines[ids[0]]):
        ids.insert(0, ids[0] - 1)
    while (ids[-1] + 1 < len(lines) and ids[-1] + 1 not in ids
           and _continues(lines[ids[-1]], lines[ids[-1] + 1])):
        ids.append(ids[-1] + 1)
    chosen = set(sel)
    text, start, end, prev = "", None, 0, None
    for li in ids:
        line = lines[li]
        for wi in range(_body(line), len(line)):
            if text:
                same = wi > _body(line) or (prev is not None and _continues(lines[prev], line))
                text += " " if same else "\n"
            if (li, wi) in chosen and start is None:
                start = len(text)
            text += line[wi][0]
            if (li, wi) in chosen:
                end = len(text)
        prev = li
    if start is None:           # only a bullet was selected
        return text, 0, 0
    # the blank is the words, not the punctuation round them
    while end > start + 1 and text[end - 1] in _END:
        end -= 1
    if text[end - 1] == ")" and "(" not in text[start:end] and end > start + 1:
        end -= 1
    if text[start] == "(" and ")" not in text[start:end] and end > start + 1:
        start += 1
    return text, start, end


def selected_text(lines: list, sel: list) -> str:
    """The selected words themselves, as they read."""
    out, prev = "", None
    for li, wi in sel:
        if wi < _body(lines[li]):
            continue
        if out:
            same = prev == li or (prev is not None and _continues(lines[prev], lines[li]))
            out += " " if same else "\n"
        out += lines[li][wi][0]
        prev = li
    return out


def _unmarked(text: str) -> tuple:
    """A cloze's text without its markers: (plain, where each character is in
    `text`, whether it is already in a blank)."""
    plain, at, hidden, pos = "", [], [], 0
    for m in _CLOZE.finditer(text):
        for i in range(pos, m.start()):
            plain += text[i]; at.append(i); hidden.append(False)
        for i in range(m.start(1), m.end(1)):
            plain += text[i]; at.append(i); hidden.append(True)
        pos = m.end()
    for i in range(pos, len(text)):
        plain += text[i]; at.append(i); hidden.append(False)
    return plain, at, hidden


def _is_word(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def cloze_into(existing: str, text: str, start: int, end: int, n: int) -> tuple:
    """Blank a selection (from sentence()) in the editor's text, as cloze n.

    Returns (new text, what happened): "cloze" when something was blanked,
    "text" when a whole line went in with nothing blanked yet, "hidden" when
    it already is, "" when there was nothing to do."""
    if end <= start:
        return existing, ""
    whole = not any(_is_word(c) for c in text[:start] + text[end:])
    plain, at, hidden = _unmarked(existing)
    found, seen = -1, False
    p = plain.find(text)
    if p >= 0:
        found = p + start
        if any(hidden[found:p + end]):
            return existing, "hidden"
    elif whole:
        # a label or a word on its own: blank it where the card says it
        phrase, i = text[start:end], -1
        while found < 0:
            i = plain.find(phrase, i + 1)
            if i < 0:
                break
            j = i + len(phrase)
            if (i and _is_word(plain[i - 1])) or (j < len(plain) and _is_word(plain[j])):
                continue
            if any(hidden[i:j]):
                seen = True
            else:
                found = i
        if found < 0 and seen:
            return existing, "hidden"
    if found >= 0:
        a, b = at[found], at[found + end - start - 1] + 1
        return existing[:a] + "{{c%d::%s}}" % (n, existing[a:b]) + existing[b:], "cloze"
    new = text if whole else "%s{{c%d::%s}}%s" % (text[:start], n, text[start:end], text[end:])
    return append(existing, new), "text" if whole else "cloze"


def append(existing: str, text: str) -> str:
    return existing.rstrip() + "\n" + text if existing.strip() else text
