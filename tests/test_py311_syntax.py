"""The package supports Python 3.11, whose parser is stricter about f-strings than 3.12 and newer.

A suite that runs on a newer interpreter never meets the error, so CI on 3.11 is where it showed up. This
reads every source file and refuses the two f-string forms that only 3.12 accepts: a backslash, or the
enclosing quote character, inside a replacement field.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = {".venv", "node_modules", ".git", ".worktrees", "build", "hosted", ".local"}
QUOTE = re.compile(r'[rRbBfF]*("""|\'\'\'|"|\')')


def sources():
    for path in sorted(ROOT.rglob("*.py")):
        if not SKIP.intersection(path.relative_to(ROOT).parts):
            yield path


def three_twelve_only(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    found = []
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.JoinedStr):
            continue
        opening = QUOTE.match(ast.get_source_segment(text, node) or "")
        if not opening:
            continue
        quote = opening.group(1)
        for part in node.values:
            if not isinstance(part, ast.FormattedValue):
                continue
            field = ast.get_source_segment(text, part.value) or ""
            if "\\" in field or quote in field or ("\n" in field and len(quote) == 1):
                found.append(f"{path.relative_to(ROOT)}:{node.lineno}: {field[:60]!r}")
    return found


def test_no_f_string_needs_python_3_12():
    problems = [line for path in sources() for line in three_twelve_only(path)]
    assert not problems, "f-string replacement fields that Python 3.11 cannot parse:\n" + "\n".join(problems)
