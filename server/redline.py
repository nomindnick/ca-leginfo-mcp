"""Subdivision-anchored redline engine (SPEC §10).

Produces a display-ready markdown redline between two versions of legal
text — `*italics*` = added, `~~strikeout~~` = deleted, the official
California bill-print convention — plus a structured change list.

Why not a flat word-level diff: on wholesale rewrites SequenceMatcher
anchors on incidental shared words and interleaves unrelated provisions
(the spike produced hunks like `~~meeting during~~ *physical disability
or*`). Legal redlines need structure first:

1. Tokenize whitespace-insensitively — sources differ in layout
   (chaptered-bill lobs vs. law lobs), never in words; flowed words
   yield zero phantom hunks across sources.
2. Segment both versions before subdivision markers (`(a)`, `(1)`,
   `(A)`, `(i)`) that follow sentence-ending punctuation. Content-derived,
   so both sources segment identically despite layout noise.
3. Align segments; inside `replace` ranges, pair segments by similarity
   ratio (floor 0.5, order-preserving greedy). Unpaired segments render
   as whole-provision strikeout/insert.
4. Word-diff only within paired segments; absorb equal runs of ≤2 tokens
   between adjacent changes (the matcher anchoring on a stray "of" would
   otherwise split one logical replacement into three hunks).
5. Annotate relocations: a deleted provision that reappears as an
   insertion with its body EXACTLY unchanged (only the leading
   subdivision designator may differ — a renumber) gets `[moved]`
   appended to both redline lines and ``moved: true`` on both change
   entries. Pairing is order-preserving by design (step 3), so a
   provision that crossed others during a renumbering renders as
   strikeout + insert; the marker tells the reader it relocated or
   renumbered without textual change. Exact match only — the 2026-08
   adversarial pass measured a 0.9-similarity tier marking substantive
   amendments (fee increases, may→shall) as "moved" on half of real
   occurrences; a missed move is cosmetic, a false one lies.

Contract fixtures: the Gov. Code § 54953 version chain in
tests/fixtures/sec54953/ (sunset branches, double-jointing, a wholesale
rewrite) with golden outputs pinned by tests/test_redline.py.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

_WORD = re.compile(r"\S+")

# Subdivision markers following sentence-ending punctuation start a new
# segment: "… of this chapter. (b) Notwithstanding …" splits before "(b)".
# `\s*` (not `\s+`): flattened bill lobs sometimes glue the marker to the
# punctuation ("…in Sudan.(2) Investments…") while law lobs space it —
# both sources must segment identically or identical text redlines dirty.
_SEG_MARK = re.compile(r"(?<=[.:;])\s*(?=\([a-zA-Z0-9]{1,4}\)\s)")

# The complementary glue: bill lobs also print the marker glued to the
# FOLLOWING word ("(a)The", '(4)"Double-decker') where law lobs space
# it. Without normalization the glued side neither segments (no
# whitespace after the marker) nor tokenizes like the spaced side, so
# word-identical text fabricates whole phantom provisions. Three
# glue shapes, all observed fabricating real phantoms: after sentence
# punctuation (RTC 214), at the very start of a block body (FGC
# 8041's "(a)The …"), and marker CHAINS at those anchors (WIC 11466's
# '(f)(1)"Program'). The whole run of consecutive markers is
# re-spaced in one match; mid-sentence citation chains ("subdivision
# (a)(1) of Section 3") sit after a word, match no anchor, and are
# reproduced untouched.
_DEGLUE = re.compile(
    r"(?:^|(?<=[.:;]))\s*((?:\([a-zA-Z0-9]{1,4}\)\s*)+)(?=\S)")
_MARK = re.compile(r"\([a-zA-Z0-9]{1,4}\)")


def _respace(m: re.Match) -> str:
    lead = "" if m.start() == 0 else " "
    return lead + " ".join(_MARK.findall(m.group(1))) + " "

# Below this similarity ratio, replaced segments are unrelated provisions:
# render delete + insert, not a word-level edit.
_PAIR_FLOOR = 0.5

# Change-list context window, in tokens of the old text.
_CONTEXT = 6


@dataclass
class Change:
    """One entry of the structured change list.

    kind: "edit" (word-level change within a paired segment),
    "new_provision" / "deleted_provision" (whole unpaired segment —
    the provision text is self-locating, so no context is attached).
    moved: this provision relocated rather than changed — its
    counterpart entry carries the same flag.
    """
    kind: str
    deleted: str | None = None
    added: str | None = None
    context_before: str = ""
    context_after: str = ""
    moved: bool = False


@dataclass
class Redline:
    markdown: str
    changes: list[Change] = field(default_factory=list)

    @property
    def identical(self) -> bool:
        """True when the versions carry no textual change — tools must
        assert sameness affirmatively, never leave it implied (SPEC §12)."""
        return not self.changes


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text)


# Typography folds: mid-2000s bill lobs print U+2011 non-breaking
# hyphens and curly quotes where law lobs print ASCII — character-
# identical statute text must never redline dirty (~0.5% of real
# cross-source pairs otherwise show phantom edits like
# `~~full‑time~~ *full-time*`).
_FOLDS = str.maketrans({"‐": "-", "‑": "-",
                        "‘": "'", "’": "'",
                        "“": '"', "”": '"'})


def _segments(text: str) -> list[str]:
    """Empty text has no segments — a repealed block's empty body must
    not become one empty segment and fabricate a phantom change."""
    flowed = " ".join(text.translate(_FOLDS).split())
    flowed = _DEGLUE.sub(_respace, flowed)
    return _SEG_MARK.split(flowed) if flowed else []


def _merge_ops(ops: list) -> list:
    """Absorb equal runs of ≤2 tokens sandwiched between changes, then
    coalesce the adjacent changes into one replace hunk."""
    merged: list = []
    for idx, (tag, i1, i2, j1, j2) in enumerate(ops):
        if (tag == "equal" and i2 - i1 <= 2
                and merged and merged[-1][0] != "equal"
                and idx + 1 < len(ops) and ops[idx + 1][0] != "equal"):
            tag = "replace"
        if merged and merged[-1][0] != "equal" and tag != "equal":
            p = merged[-1]
            merged[-1] = ("replace", p[1], i2, p[3], j2)
        else:
            merged.append((tag, i1, i2, j1, j2))
    return merged


def _word_diff(old: str, new: str) -> tuple[str, list[Change]]:
    a, b = _tokens(old), _tokens(new)
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    out: list[str] = []
    changes: list[Change] = []
    for tag, i1, i2, j1, j2 in _merge_ops(sm.get_opcodes()):
        if tag == "equal":
            out.extend(a[i1:i2])
            continue
        deleted, added = " ".join(a[i1:i2]), " ".join(b[j1:j2])
        if deleted:
            out.append(f"~~{deleted}~~")
        if added:
            out.append(f"*{added}*")
        changes.append(Change(
            kind="edit",
            deleted=deleted or None,
            added=added or None,
            context_before=" ".join(a[max(0, i1 - _CONTEXT):i1]),
            context_after=" ".join(a[i2:i2 + _CONTEXT])))
    return " ".join(out), changes


def _pair(olds: list[str],
          news: list[str]) -> list[tuple[int | None, int | None]]:
    """Order-preserving greedy pairing of replaced segments by ratio."""
    pairs: list[tuple[int | None, int | None]] = []
    j0 = 0
    for i, o in enumerate(olds):
        best, best_j = _PAIR_FLOOR, None
        for j in range(j0, len(news)):
            r = difflib.SequenceMatcher(None, o, news[j],
                                        autojunk=False).ratio()
            if r > best:
                best, best_j = r, j
        if best_j is None:
            pairs.append((i, None))
        else:
            for j in range(j0, best_j):
                pairs.append((None, j))
            pairs.append((i, best_j))
            j0 = best_j + 1
    pairs.extend((None, j) for j in range(j0, len(news)))
    return pairs


# Moved-provision floor: short provisions ("(b) Reserved.") recur as
# boilerplate and would pair spuriously even under exact matching. The
# floor applies to the body AFTER the designator strip.
_MOVED_MIN = 80

# Leading subdivision-designator run: "(f) ", "(3)(A) ". Stripping it
# before comparison is what lets a pure renumber ("(f) text" ->
# "(e) text") count as a move while ANY body change disqualifies.
_LEAD_MARKS = re.compile(r"^(?:\([a-zA-Z0-9]{1,4}\)\s*)+")


def _annotate_moves(lines: list[str], changes: list[Change]) -> None:
    """Flag deleted provisions that reappear as insertions with their
    body EXACTLY unchanged (leading designator aside): `[moved]` on both
    redline lines, moved=True on both change entries. Exact match only,
    one-to-one, O(n) — see module docstring for why no similarity tier."""
    def body(text: str) -> str:
        return _LEAD_MARKS.sub("", text)

    ins_at: dict[str, list[Change]] = {}
    for c in changes:
        if c.kind == "new_provision" and len(body(c.added)) >= _MOVED_MIN:
            ins_at.setdefault(body(c.added), []).append(c)
    if not ins_at:
        return
    line_at: dict[str, list[int]] = {}
    for i, ln in enumerate(lines):
        line_at.setdefault(ln, []).append(i)
    for d in changes:
        if d.kind != "deleted_provision" or \
                len(body(d.deleted)) < _MOVED_MIN:
            continue
        matches = ins_at.get(body(d.deleted))
        if not matches:
            continue
        n = matches.pop(0)
        d.moved = n.moved = True
        for text in (f"~~{d.deleted}~~", f"*{n.added}*"):
            idxs = line_at.get(text)
            if idxs:
                i = idxs.pop(0)
                lines[i] = f"{lines[i]} `[moved]`"


def redline(old: str, new: str) -> Redline:
    """Markdown redline of two statute/bill texts, one line per segment,
    plus the structured change list. Whitespace-insensitive throughout."""
    A, B = _segments(old), _segments(new)
    sm = difflib.SequenceMatcher(a=A, b=B, autojunk=False)
    lines: list[str] = []
    changes: list[Change] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            lines.extend(A[i1:i2])
        elif tag == "delete":
            for s in A[i1:i2]:
                lines.append(f"~~{s}~~")
                changes.append(Change(kind="deleted_provision", deleted=s))
        elif tag == "insert":
            for s in B[j1:j2]:
                lines.append(f"*{s}*")
                changes.append(Change(kind="new_provision", added=s))
        else:
            olds, news = A[i1:i2], B[j1:j2]
            for oi, nj in _pair(olds, news):
                if nj is None:
                    lines.append(f"~~{olds[oi]}~~")
                    changes.append(Change(kind="deleted_provision",
                                          deleted=olds[oi]))
                elif oi is None:
                    lines.append(f"*{news[nj]}*")
                    changes.append(Change(kind="new_provision",
                                          added=news[nj]))
                else:
                    marked, ch = _word_diff(olds[oi], news[nj])
                    lines.append(marked)
                    changes.extend(ch)
    _annotate_moves(lines, changes)
    return Redline(markdown="\n".join(lines), changes=changes)
