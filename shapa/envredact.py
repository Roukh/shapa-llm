"""Redaction of secret values from a program's output.

``Redactor`` is the streaming one used on stdout and stderr: it removes every
run of 8 or more characters that appears in a secret value or in one of its
encoded forms (reversed, URL-encoded, JSON-escaped, base64 at the three byte
alignments in the standard and URL-safe alphabets, hex), ignoring whitespace and
invisible characters between the characters, so a value printed one chunk per
line is caught. It carries the last 7 characters of the stream between calls,
so a value split across writes is caught too. Values and encodings shorter than
8 characters are matched whole. Whatever the redaction cannot see, at most 7
consecutive characters of one value, still gets through: that is the bound,
and printing a 7-character slice of a value is the one thing it cannot stop.

``whole_forms`` and ``redact_whole`` are the strict variant for files: whole
values only, because ordinary text shares 8-character runs with a URL value.
"""

from __future__ import annotations

import base64
import json
import unicodedata
import urllib.parse

REDACTED = "[REDACTED]"
WINDOW = 8
#: An encoded form shorter than a window is matched whole only from this length: shorter
#: ones (the hex of one character) would garble ordinary output.
MIN_SHORT_ENCODED = 6


def _ignorable(ch: str) -> bool:
    return ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf")


def _fold(ch: str) -> str:
    """The character as the matcher compares it: compatibility-normalised (fullwidth and other look-alike
    forms become the plain character) and case-folded, so a value printed in capitals matches too."""
    return unicodedata.normalize("NFKC", ch).casefold()


def _squash(text: str) -> str:
    return "".join(_fold(ch) for ch in text if not _ignorable(ch))


def _encoded_forms(value: str, alignments: bool) -> set[str]:
    forms = {urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value),
             json.dumps(value, ensure_ascii=True)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]}
    raw = value.encode("utf-8", "surrogateescape")
    for start in ((0, 1, 2) if alignments else (0,)):
        part = raw[start:]
        if not part:
            continue
        for b64 in (base64.b64encode(part), base64.urlsafe_b64encode(part)):
            text = b64.decode("ascii")
            forms.update((text, text.rstrip("=")))
    forms.update((raw.hex(), raw.hex().upper()))
    return forms


def whole_forms(value: str) -> set[str]:
    """The value and its encoded forms, each also reversed."""
    forms = {value} | _encoded_forms(value, alignments=False)
    forms |= {f[::-1] for f in forms}
    return {f for f in forms if f}


class Redactor:
    """Streaming redaction of one output stream. One instance per stream, fed in order. Runs of 8 or more
    characters match regardless of case and of fullwidth or other compatibility forms; a value or encoding
    shorter than a run is matched whole and as written."""

    def __init__(self, values):
        windows: set[str] = set()
        exact: set[str] = set()
        for value in values:
            if not value:
                continue
            plain = {value, value[::-1]}
            encoded = _encoded_forms(value, alignments=True)
            encoded |= {f[::-1] for f in encoded}
            for form in plain | encoded:
                squashed = _squash(form)
                if len(squashed) >= WINDOW:
                    windows.update(squashed[i:i + WINDOW] for i in range(len(squashed) - WINDOW + 1))
                elif form in plain or len(form) >= MIN_SHORT_ENCODED:
                    exact.add(form)
        self._windows = windows
        self._exact = sorted((e for e in exact if e), key=len, reverse=True)
        self._tail = WINDOW - 1
        self._squashed_ctx = ""
        self._raw_ctx = ""

    def feed(self, text: str) -> str:
        if not text or not (self._windows or self._exact):
            return text
        spans = self._exact_spans(text) + self._window_spans(text)
        self._raw_ctx = (self._raw_ctx + text)[-self._tail:]
        if not spans:
            return text
        spans.sort()
        merged = [list(spans[0])]
        for start, end in spans[1:]:
            if start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        out, at = [], 0
        for start, end in merged:
            out.append(text[at:start])
            out.append(REDACTED)
            at = end
        out.append(text[at:])
        return "".join(out)

    def _exact_spans(self, text: str) -> list[tuple[int, int]]:
        if not self._exact:
            return []
        ctx = self._raw_ctx
        haystack = ctx + text
        spans = []
        for piece in self._exact:
            at = haystack.find(piece)
            while at != -1:
                end = at + len(piece)
                if end > len(ctx):  # a match wholly inside the earlier output is already out
                    spans.append((max(at, len(ctx)) - len(ctx), end - len(ctx)))
                at = haystack.find(piece, at + 1)
        return spans

    def _window_spans(self, text: str) -> list[tuple[int, int]]:
        positions: list[int] = []  # for each folded character, where it came from in the text
        folded: list[str] = []
        for i, ch in enumerate(text):
            if not _ignorable(ch):
                for part in _fold(ch):
                    folded.append(part)
                    positions.append(i)
        new = "".join(folded)
        ctx = self._squashed_ctx
        squashed = ctx + new
        self._squashed_ctx = squashed[-self._tail:]
        if not self._windows or len(squashed) < WINDOW:
            return []
        windows = self._windows
        runs: list[list[int]] = []
        for p in range(len(squashed) - WINDOW + 1):
            if squashed[p:p + WINDOW] in windows:
                if runs and p <= runs[-1][1]:
                    runs[-1][1] = p + WINDOW
                else:
                    runs.append([p, p + WINDOW])
        spans = []
        base = len(ctx)
        for start, end in runs:
            if end <= base:
                continue
            first = max(start, base) - base
            spans.append((positions[first], positions[end - base - 1] + 1))
        return spans


def redact(text: str, values) -> str:
    """One-shot redaction of a whole text."""
    return Redactor(values).feed(text)


def redact_whole(text: str, pieces: list[str]) -> str:
    """Replace each whole piece (longest first, so a long value goes before its substring)."""
    if not text:
        return text
    for piece in pieces:
        if piece in text:
            text = text.replace(piece, REDACTED)
    return text


def whole_pieces(values) -> list[str]:
    pieces: set[str] = set()
    for value in values:
        if value:
            pieces |= whole_forms(value)
    return sorted(pieces, key=len, reverse=True)
