"""The instruction-like phrases of ``assets/injection-patterns.json``, read once.

``phrases`` and ``fragments`` are the learning loop's hint (:data:`HINT`, a warning only). ``phrases`` alone are what the engine
REFUSES an agent's stage-0 rule for (:func:`phrase`): stage 0 is delivered to every session whole, so text that tells the reader to
ignore what it was given must not reach it from an agent's pen (the operator's CLI is exempt). The hosted skill verifier reads the same
file (``hosted/src/injection-patterns.json`` is a byte copy; tests/test_parity.py).
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

PATH = Path(__file__).resolve().parent / "assets" / "injection-patterns.json"
DATA: dict = json.loads(PATH.read_text(encoding="utf-8"))
HINT = re.compile("|".join(f"(?:{e['re']})" for part in ("phrases", "fragments") for e in DATA[part]), re.I)
_PHRASES = [(e["id"], re.compile(e["re"], re.I)) for e in DATA["phrases"]]
_ZERO = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\x00-\x1f\x7f-\x9f]")


def phrase(text: str) -> str | None:
    """The id of the first instruction-like phrase in *text* (normalised: NFKC, invisible characters turned into spaces), or None."""
    t = _ZERO.sub(" ", unicodedata.normalize("NFKC", str(text or "")))
    for pid, rx in _PHRASES:
        if rx.search(t):
            return pid
    return None
