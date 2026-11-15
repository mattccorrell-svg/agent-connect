# Copyright (C) 2026 Matthew Correll (Agent Connect modifications)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

"""First Aid pages from the user's own PDF (SPEC 34).

Ported from UBridge's firstaid.py (same author, contributed to Agent
Connect): the page-finding logic is UBridge's, unchanged in substance.

The user chooses a PDF they have (firstAidPick, Anki's own file dialog). It
stays where it is: Agent Connect only reads it, on this computer, and never
copies, changes, uploads or sends it. The first time, it notes each page's
words in the add-on's user_files (first_aid_index.json, for that file), so
finding a page is quick after that.

AnKing files cards under First Aid's own sections ("#FirstAid::14_Renal::
04_Pathology::21_Nephroblastoma"), so a card's page is the one whose text has
that heading, best with its parent and chapter too (index and contents pages,
mostly page numbers, don't count). AnKing numbers a section's topics in
First Aid's order, so of the pages each could be on, the ones in that order
win: H. pylori (38) is between Proteus (36) and Spirochetes (39), not on
the flowchart pages before that name it too. Text search, not page numbers,
so it works with any edition, as long as the PDF has text: a scan (pictures
of pages) or a password-protected file says so instead.

Like core.py, this module imports nothing from aqt and nothing from the
connect_plus package, and Qt only inside the functions that read the PDF, so
the tests load it standalone (SPEC 2.1, 34.6).
"""

import json
import os
import re
import threading
import unicodedata
from bisect import bisect_right
from collections import Counter, OrderedDict
from difflib import SequenceMatcher
from functools import lru_cache

WIDTH = 1400  # a page's picture, in pixels across
NEAR = 12  # pages you can turn to either side of a card's own
HEADER = 12  # a page's first words: its running header (number, section, chapter)
INDEX_VERSION = "ac1"  # bump when words() or labels change: an older index is read again
DRAWN_KEPT = 8  # pages kept drawn in memory (turning back and forth), never on disk

# firstAidStatus's 'problem' values (SPEC 34.2)
MISSING = "missing"  # the chosen file isn't there any more
SCAN = "scan"  # no text to search (a scan), or not readable as a PDF at all
PASSWORD = "password"  # password-protected
UNAVAILABLE = "unavailable"  # PyQt6.QtPdf can't load in this Anki
PROBLEMS = (MISSING, SCAN, PASSWORD, UNAVAILABLE)

_GENERIC = {"basics", "overview", "extra", "general", "misc", "other", "features", "clinical", "treatment", "summary"}
_WORD = re.compile(r"[a-z0-9]+")
# AnKing's tags spell Greek letters out as Latin ones ("a1", "IFN-y")
_APART = re.compile(r"(?<=[0-9])(?=[a-z])|(?<=[a-z])(?=[0-9])")  # "11β" is "11 b", as AnKing's "B-Hydroxylase" has it
_NUMBERED = re.compile(r"^(\d+)_")  # AnKing's place for a topic in its section: "38_Helicobacter_pylori"
_GREEK = str.maketrans({"α": "a", "β": "b", "γ": "y", "δ": "d", "κ": "k", "μ": "u"})

# from UBridge's resources.py: how a tag's levels read as words, and which
# tags aren't a topic
_LEADING_NUMBER = re.compile(r"^\d+[_.\s-]*")
_SKIP_LEAVES = {"extra", "*"}  # "…::21_Nephroblastoma::Extra" is Nephroblastoma's
_CROSS_REF = re.compile(r"^FA[-_ ]", re.IGNORECASE)  # "FA-Cardio": a chapter filed elsewhere, not a topic
_RETIRED = re.compile(r"retired|old version", re.IGNORECASE)
_RESOURCE_WORDS = {"sketchy", "pathoma", "bootcamp", "boot camp", "b&b", "physeo", "pixorize", "first aid", "zanki", "anking"}


def _pdf():
    """Qt's PDF reader (Anki's Qt 6 builds ship it), or None. Loaded here,
    not on import, so finding pages is testable without Qt."""
    try:
        from PyQt6.QtPdf import QPdfDocument

        return QPdfDocument
    except ImportError:
        return None


def available():
    return _pdf() is not None


def words(text):
    """Lower case, one space between words: how pages and headings compare
    ("Ménière" is "meniere", "α1" is "a1")."""
    text = unicodedata.normalize("NFKD", text.casefold().translate(_GREEK))
    text = "".join(c for c in text if not unicodedata.combining(c))  # accents off; symbols still part words
    return " ".join(_WORD.findall(_APART.sub(" ", text)))


def _word(segment):
    word = _LEADING_NUMBER.sub("", segment.lstrip("#*")).replace("_", " ")
    return word.strip(" \\/-") or segment


def chain_of(key):
    """A topic's words from its tag, below the resource: "#FirstAid::14_Renal::
    04_Pathology::21_Nephroblastoma" -> ["Renal", "Pathology", "Nephroblastoma"]."""
    return [_word(p) for p in key.split("::")[1:]]


def topic_of(tag):
    """The words of the First Aid topic a tag files a card under, chapter
    first, or None for a tag that isn't one. The #FirstAid level is the tag's
    second ("#AK_Step1_v12::#FirstAid::…", AnKing's) or its first; a trailing
    "::Extra" is the topic's own. Same rules as UBridge's resources.item_of."""
    parts = [p for p in tag.split("::") if p]
    for at in (1, 0):
        if len(parts) > at and parts[at].lstrip("#").casefold() == "firstaid":
            break
    else:
        return None
    rest = parts[at + 1 :]
    if any(p[:1] in "!^$" for p in rest):
        return None
    while rest and rest[-1].casefold() in _SKIP_LEAVES:
        rest = rest[:-1]
    # one level is someone's own tag, not a chapter's topic
    if len(rest) < 2 or any(_RETIRED.search(p) for p in rest):
        return None
    chain = [_word(p) for p in rest]
    if chain[-1].casefold() in _RESOURCE_WORDS or _CROSS_REF.match(chain[-1]):
        return None
    return chain


class PdfProblem(OSError):
    """The PDF can't be read: .problem is one of PROBLEMS."""

    def __init__(self, problem, message):
        super().__init__(message)
        self.problem = problem


class PageOutOfRange(ValueError):
    def __init__(self, page, page_count):
        super().__init__("page {} is not in this PDF ({} pages)".format(page, page_count))
        self.page_count = page_count


def _open(path):
    QPdfDocument = _pdf()
    if QPdfDocument is None:
        raise PdfProblem(UNAVAILABLE, "this Anki can't read PDFs (PyQt6.QtPdf is not available)")
    doc = QPdfDocument(None)
    error = doc.load(path)
    if error in (QPdfDocument.Error.IncorrectPassword, QPdfDocument.Error.UnsupportedSecurityScheme):
        raise PdfProblem(PASSWORD, "the First Aid PDF is password-protected")
    if error == QPdfDocument.Error.FileNotFound:
        raise PdfProblem(MISSING, "the First Aid PDF is not there any more")
    if error != QPdfDocument.Error.None_:
        # damaged, or not a PDF: nothing to read in it either way
        raise PdfProblem(SCAN, "couldn't open {} as a PDF".format(os.path.basename(path)))
    return doc


def _key(path):
    st = os.stat(path)
    return "{}|{}|{}|{}".format(INDEX_VERSION, path, st.st_size, int(st.st_mtime))


def printed(labels, pages):
    """The page numbers printed on the pages, when the PDF doesn't say (its
    own labels just count from 1): a PDF with the cover and front pages first
    has First Aid's "207" as its 228th page. The number in most pages'
    running header, a steady way from the count, says how far."""
    if any(label != str(i + 1) for i, label in enumerate(labels)):
        return labels
    ahead = {}
    for i, text in enumerate(pages):
        head = text.split()[:15]
        for d in {i + 1 - int(t) for t in head if t.isdigit() and 0 < int(t) <= i + 1}:
            ahead[d] = ahead.get(d, 0) + 1
    if not ahead:
        return labels
    d, count = max(ahead.items(), key=lambda kv: kv[1])
    if not d or count < 0.3 * len(pages):
        return labels
    return [str(i + 1 - d) if i + 1 > d else label for i, label in enumerate(labels)]


def no_text(pages):
    """A scan: pictures of pages, little or no text to search."""
    return sum(len(p) > 200 for p in pages) < 0.3 * max(1, len(pages))


class FirstAid:
    def __init__(self, path, cache):
        self.path = path
        self.cache = cache
        try:
            self.key = _key(path)
        except OSError:
            self.key = ""
        self.pages = []  # each page's words
        self.labels = []  # each page's number as printed ("133")
        self.problem = ""  # one of PROBLEMS once indexing failed, else ""
        self.total = 0  # the PDF's page count, once it's open
        self.done = 0  # pages read so far
        self.finished = threading.Event()  # indexing is over, read or not
        self._lock = threading.Lock()
        self._found = {}
        self._where = None  # a word -> the pages it's on (once read)
        self._padded = []
        self._head = []  # each page's first words: its running header
        self.rows = None  # a topic -> its section's numbered topics, in order (order())
        self._placed = {}  # a row -> its topics' pages
        self._drawn = OrderedDict()  # (page, headings) -> (png, label, page count)

    @property
    def ready(self):
        return self.finished.is_set() and not self.problem and bool(self.pages)

    @property
    def progress(self):
        """How much of the PDF is indexed, 0..1."""
        if self.ready:
            return 1.0
        return round(self.done / self.total, 3) if self.total else 0.0

    # ---- the index: each page's words, once per file ------------------
    def start(self):
        """Read the pages (or the saved index) on a thread of its own."""
        threading.Thread(target=self._index, name="Agent Connect First Aid", daemon=True).start()

    def _index(self):
        try:
            if not self.key:
                raise PdfProblem(MISSING, "the First Aid PDF is not there any more")
            try:
                with open(self.cache, encoding="utf-8") as f:
                    saved = json.load(f)
                if saved.get("key") == self.key and not no_text(saved["pages"]) and len(saved["labels"]) == len(saved["pages"]):
                    self.total = len(saved["pages"])
                    self.pages, self.labels = saved["pages"], saved["labels"]
                    self.done = self.total
                    return
            except (OSError, ValueError, KeyError, TypeError):
                pass
            doc = _open(self.path)
            try:
                self.total = doc.pageCount()
                pages = []
                for i in range(self.total):
                    pages.append(words(doc.getAllText(i).text()))
                    self.done = i + 1
                labels = printed([doc.pageLabel(i) or str(i + 1) for i in range(self.total)], pages)
            finally:
                doc.close()
            if no_text(pages):
                raise PdfProblem(SCAN, "it has no text to search (a scan?)")
            self._save(pages, labels)
            self.labels, self.pages = labels, pages
        except PdfProblem as err:
            self.problem = err.problem
        except Exception as err:  # never take Anki down over a PDF
            print("Agent Connect: First Aid PDF: {}".format(err))
            self.problem = SCAN  # unreadable: choosing another PDF is the way out either way
        finally:
            self.finished.set()

    def _save(self, pages, labels):
        """The index, for next time. A failed write costs only the re-read."""
        tmp = "{}.{}.tmp".format(self.cache, threading.get_ident())
        try:
            os.makedirs(os.path.dirname(self.cache), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"key": self.key, "pages": pages, "labels": labels}, f)
            os.replace(tmp, self.cache)  # whole or not at all
        except OSError as err:
            print("Agent Connect: couldn't save the First Aid index: {}".format(err))
            try:
                os.remove(tmp)
            except OSError:
                pass

    # ---- a card's page --------------------------------------------------
    @staticmethod
    def _trim(chain):
        chain = [c for c in chain if words(c)]
        while chain and words(chain[-1]) in _GENERIC:
            chain.pop()
        return chain

    def order(self, tags):
        """AnKing's numbered topics, from the cards' First Aid tags: each
        section's in a row, as First Aid has them, for find."""
        sections = {}
        for tag in tags:
            parts = tag.split("::")
            m = _NUMBERED.match(parts[-1])
            if m and len(parts) >= 4 and parts[1].lstrip("#").casefold() == "firstaid":
                chain = self._trim(chain_of("::".join(parts[1:])))
                if chain:
                    sections.setdefault("::".join(parts[:-1]).casefold(), {})[int(m.group(1))] = tuple(chain)
        rows = {}
        for topics in sections.values():
            row = tuple(topics[n] for n in sorted(topics))
            for chain in row:
                rows.setdefault(tuple(map(words, chain)), row)
        self.rows = rows

    def find(self, chain):
        """The page for a First Aid tag's words, chapter first ("Renal",
        "Pathology", "Nephroblastoma"): the heading itself counts most, then
        its parent, then the chapter's name in the page's running header;
        a numbered topic's, in order with its section's others (order())."""
        chain = self._trim(chain)
        if not chain or not self.ready:
            return None
        key = tuple(map(words, chain))
        if key not in self._found:
            row = (self.rows or {}).get(key)
            if row is not None and row not in self._placed:
                self._placed[row] = self._in_order(row)
            found = self._placed[row].get(key) if row is not None else None
            # a row of a table or list ("Amniocentesis vs CVS" under "Pregnancy")
            # isn't a heading: then its parent's page, as far up as a topic
            # (chapter › section › topic), never a whole section ("Pathology")
            if found is None:
                found = self._best(chain)
            chain = chain[:-1]
            while found is None and len(chain) >= 3:
                found = self._best(chain)
                chain = chain[:-1]
            self._found[key] = found
        return self._found[key]

    def _in_order(self, row):
        """A section's topics' pages: of the pages each could be on (_scores),
        the ones in the row's order that score most together; a topic with
        none in order is left to find."""
        # ends: each (topic, page) a run in order can end on, with its total
        # and the end before it; best: the pages ends are on so far, sorted,
        # with the best total on that page or before
        ends = []
        pages = []
        best = []  # (index into ends)
        for i, chain in enumerate(row):
            new = []
            for page, score in self._scores(list(chain)).items():
                k = bisect_right(pages, page) - 1
                before = best[k] if k >= 0 else -1
                new.append((i, page, score + (ends[before][2] if before >= 0 else 0.0), before))
            for e in new:
                ends.append(e)
                at = bisect_right(pages, e[1])
                pages.insert(at, e[1])
                best.insert(at, len(ends) - 1)
            for k in range(1, len(best)):  # a page's best: its own, or one before it
                if ends[best[k - 1]][2] >= ends[best[k]][2]:
                    best[k] = best[k - 1]
        out = {}
        e = max(range(len(ends)), key=lambda e: ends[e][2], default=-1)
        while e >= 0:
            i, page, _, e = ends[e]
            out[tuple(map(words, row[i]))] = page
        return out

    def _best(self, chain):
        scores = self._scores(chain)
        return max(scores, key=lambda i: (scores[i], -i)) if scores else None

    def _scores(self, chain):
        """The pages a topic could be on, and how well each fits (6 or more)."""
        leaf = words(chain[-1])
        # its parents below the section, nearest first ("*Pyrimidine Synthesis
        # Inhibitors" is AnKing's grouping, "Antimetabolites" First Aid's); with
        # nothing between, the section, in the running header ("RESPIRATORY—
        # PATHOLOGY": a word that's on most pages anywhere else)
        parents = [words(c) for c in reversed(chain[2:-1])]
        section = words(chain[1]) if len(chain) > 2 and not parents else ""
        chapter = words(chain[0]).split()[0] if chain and words(chain[0]) else ""
        # its words together, in order: a page that only has them here and
        # there ("postpartum" in one place, "infection" in another) isn't it,
        # unless it's its parent's page in its own chapter too (a row of a
        # table: "Cystine" in Renal's Kidney stones)
        names = [n.split() for n in names_of(chain[-1]) if " " in n or len(n) >= 6]
        scores = {}
        # only pages with most of its words (or of one of its names): any that
        # could count has them
        for i in sorted(self._pages_with([leaf.split(), *names])):
            text = self._padded[i]  # " its words ", for whole words
            score = 0.0
            # the running header, at the top, names the chapter (AnKing files it
            # there too); not a heading further down ("Drug reactions—hematologic")
            head = self._head[i]
            ours = bool(chapter) and any(t.startswith(chapter[:5]) for t in head[:HEADER])
            under = any(" {} ".format(p) in text for p in parents) or (
                ours and bool(section) and " {} ".format(section) in " {} ".format(" ".join(head))
            )
            if " {} ".format(leaf) in text:
                score += 10
            else:
                tokens = text.split()
                have = set(tokens)
                if under and ours and sum(w in have for w in leaf.split()) >= 0.6 * len(leaf.split()):
                    score += 3
                for name in names:
                    # a misspelled tag ("Stapholycoccal") or one of its names
                    # ("Wilson disease" for "Wilson Disease (Hepatolenticular
                    # Degeneration)") still finds it
                    if sum(w in have for w in name) >= 0.6 * len(name) and next(_runs(tokens, name), None) is not None:
                        score = 7
                        break
            if not score:
                continue
            if under:
                score += 4
            if ours:
                score += 4
            if score >= 6:
                scores[i] = score
        return scores

    def _pages_with(self, groups):
        """The pages with most (60%) of one group's words: a topic's, or one of
        its names'. Not the index or contents (mostly page numbers)."""
        if self._where is None:
            where = {}
            for i, text in enumerate(self.pages):
                tokens = text.split()
                # the index and contents: mostly page numbers (not a page of
                # dermatomes, "C5", "T10": a letter's number is a digit or two)
                if not tokens or sum(t.isdigit() and len(t) > 1 for t in tokens) > 0.15 * len(tokens):
                    continue
                for w in set(tokens):
                    where.setdefault(w, []).append(i)
            self._padded = [" {} ".format(text) for text in self.pages]
            self._head = [text.split(maxsplit=HEADER + 8)[: HEADER + 8] for text in self.pages]
            self._where = where
        found = set()
        for ws in groups:
            if not ws:
                continue
            have = Counter(i for w in set(ws) for i in self._where.get(w, ()))
            found.update(i for i, n in have.items() if n >= 0.6 * len(set(ws)))
        return found

    def label(self, page):
        return self.labels[page] if 0 <= page < len(self.labels) else str(page + 1)

    def pages_for(self, tags, all_tags):
        """firstAidFind's 'pages': each tag's page and its printed number, or
        None (not a First Aid topic, or no page has it). all_tags() is the
        collection's tag list, read once for AnKing's order. {} until ready."""
        if not self.ready:
            return {}
        if self.rows is None:
            self.order(all_tags())
        out = {}
        for tag in tags:
            chain = topic_of(tag)
            n = self.find(chain) if chain else None
            out[tag] = None if n is None else {"page": n, "label": self.label(n)}
        return out

    # ---- a page's picture ------------------------------------------------
    def render(self, page, headings=()):
        """A page as a PNG, its heading lightly highlighted: the first of
        `headings` (the topic's, then its parent's) found on it. With several
        topics on the page, a list of those lists: each one's.
        -> (png bytes, the page's printed number, the PDF's page count);
        PageOutOfRange for a page the PDF doesn't have."""
        from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QSize
        from PyQt6.QtGui import QColor, QImage, QPainter

        if isinstance(headings, str):
            headings = [headings]
        topics = [h for h in headings if isinstance(h, list)] or [list(headings)]
        key = (page, json.dumps(topics))
        with self._lock:
            if key in self._drawn:
                self._drawn.move_to_end(key)
                return self._drawn[key]
            doc = _open(self.path)
            try:
                count = doc.pageCount()
                if not 0 <= page < count:
                    raise PageOutOfRange(page, count)
                size = doc.pagePointSize(page)
                scale = WIDTH / max(1.0, size.width())
                img = doc.render(page, QSize(WIDTH, round(size.height() * scale)))
                if img.isNull():
                    raise PdfProblem(SCAN, "couldn't draw page {}".format(page))
                img = img.convertToFormat(QImage.Format.Format_ARGB32)
                # white behind it (some PDFs leave it see-through)
                out = QImage(img.size(), QImage.Format.Format_RGB32)
                out.fill(QColor("white"))
                painter = QPainter(out)
                painter.drawImage(0, 0, img)
                spots = {spot for heads in topics for spot in self._spots(doc, page, heads)}
                for x, y, w, h in spots:
                    x, y, w, h = (v * scale for v in (x, y, w, h))
                    painter.fillRect(round(x - 4), round(y - 2), round(w + 8), round(h + 4), QColor(250, 204, 21, 90))
                painter.end()
                # the number printed on it: the index's, else the PDF's own
                label = self.label(page) if self.ready else (doc.pageLabel(page) or str(page + 1))
            finally:
                doc.close()
            data = QByteArray()
            buf = QBuffer(data)
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            out.save(buf, "PNG")
            drawn = (bytes(data), label, count)
            self._drawn[key] = drawn
            while len(self._drawn) > DRAWN_KEPT:
                self._drawn.popitem(last=False)
            return drawn

    @staticmethod
    def _spots(doc, page, headings):
        """Where the heading is on the page (points), a box per line it's on."""
        text = doc.getAllText(page).text()
        for heading in headings:
            span = heading_span(text, heading)
            if span is None:
                continue
            # the PDF counts some characters differently from its text (a
            # line break, a symbol), so a box can come out a letter or two
            # off: the one around these very words
            want = words(text[span[0] : span[1]])
            for shift in (0, -1, 1, -2, 2, -3, 3):
                sel = doc.getSelectionAtIndex(page, span[0] + shift, span[1] - span[0])
                if words(sel.text()) == want:
                    break
            else:
                sel = doc.getSelectionAtIndex(page, span[0], span[1] - span[0])
            rects = [b.boundingRect() for b in sel.bounds()]
            # the selection comes as pieces: join those on one line
            lines = []
            for r in sorted(rects, key=lambda r: (round(r.top()), r.left())):
                if lines and abs(lines[-1][1] - r.top()) < 3:
                    line = lines[-1]
                    line[0], line[2] = min(line[0], r.left()), max(line[2], r.right())
                    line[3] = max(line[3], r.bottom())
                else:
                    lines.append([r.left(), r.top(), r.right(), r.bottom()])
            if lines:
                return [(round(l, 1), round(t, 1), round(r - l, 1), round(b - t, 1)) for l, t, r, b in lines]
        return []


_TOKEN = re.compile(r"[^\W_]+")


def _close(a, b):
    """The same word, give or take a typo ("stapholycoccal", "staphylococcal")."""
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 2:
        return False
    return _typo(a, b)


@lru_cache(maxsize=1 << 16)
def _typo(a, b):
    # the same few word pairs come up again and again; most aren't close,
    # which counting their letters (quick_ratio) already says
    m = SequenceMatcher(None, a, b)
    return m.quick_ratio() >= 0.8 and m.ratio() >= 0.8


def _runs(tokens, want):
    """Where `want`'s words are in `tokens`, in order, a typo forgiven: each start."""
    starts = {t for t in set(tokens) if _close(t, want[0])}  # the page's words, each once
    for i in range(len(tokens) - len(want) + 1):
        if tokens[i] in starts and all(_close(tokens[i + j], w) for j, w in enumerate(want[1:], 1)):
            yield i


_ALSO = re.compile(r"\s+(?:and|vs|versus|or|&)\.?\s+|\s*/\s*", re.I)


def names_of(heading):
    """A heading's words, and what else First Aid may call it: "Wilson Disease
    (Hepatolenticular Degeneration)" is "Wilson disease" or "hepatolenticular
    degeneration"; "Hypospadias and Epispadias" is either one."""
    out = [heading]
    inside = re.findall(r"\(([^)]*)\)?", heading)
    base = re.sub(r"\([^)]*\)?", " ", heading)
    out += [base, *inside]
    for name in [base, *inside]:
        parts = _ALSO.split(name)
        if len(parts) > 1:
            out += parts
    seen = []
    for name in map(words, out):
        if name and name not in seen and name not in _GENERIC:
            seen.append(name)
    return seen


def heading_span(text, heading):
    """Where a heading is in a page's text: its words in order, across line
    breaks, a typo forgiven; at the start of a line (a heading, or a table's
    first column) before a mention in a sentence. (start, end) or None."""
    want = words(heading).split()
    if not want:
        return None
    tokens = [(m.start(), m.end(), w) for m in _TOKEN.finditer(text) for w in words(m.group()).split()]
    first = None
    for i in _runs([t[2] for t in tokens], want):
        span = (tokens[i][0], tokens[i + len(want) - 1][1])
        before = text[: span[0]].rstrip(" \t")
        if not before or before[-1] in "\n\r ":
            return span
        first = first or span
    return first


def headings_of(chain):
    """What to highlight for a topic's tag words: the topic's own heading,
    then its parent's, as far up as a topic (not "Pathology")."""
    chain = [c for c in chain if words(c) and words(c) not in _GENERIC]
    return [name for heading in list(reversed(chain[2:])) or chain[-1:] for name in names_of(heading)]


# ---- the chosen PDF, one at a time ----------------------------------------
_current = None


def current(path, cache, index=True):
    """The chosen PDF (indexing on its own thread the first time, and again
    when the file changes), or None: no path, Qt can't read PDFs, or the file
    isn't there. index=False (firstAidPage, which starts nothing): the one
    already known, else one that isn't indexed and isn't kept."""
    global _current
    if not path or not available() or not os.path.isfile(path):
        return None
    try:
        key = _key(path)
    except OSError:
        return None
    if _current is None or _current.path != path or _current.key != key:
        if not index:
            return FirstAid(path, cache)
        _current = FirstAid(path, cache)
        _current.start()
    return _current


def status_of(path, fa):
    """firstAidStatus's reply: path is the chosen PDF ("" for none) and fa
    its current(). 'file' is the file's name only, never where it is."""
    out = {"file": os.path.basename(path) if path else None, "pageCount": 0,
           "ready": False, "progress": 0.0, "problem": None}
    if not available():
        out["problem"] = UNAVAILABLE
    elif path and fa is None:
        out["problem"] = MISSING
    elif fa is not None:
        out.update(pageCount=fa.total, ready=fa.ready, progress=fa.progress,
                   problem=fa.problem or None)
    return out
