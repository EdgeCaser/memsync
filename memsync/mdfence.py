"""
Fenced code block tracking for the small Markdown scanners in stale.py and
context.py.

A fence opens on a line starting with three or more backticks or tildes, and
closes only on a line made of the SAME character, at least as many of them,
and nothing else (CommonMark). A plain toggle on any ``` or ~~~ line gets
this wrong when a block quotes another fence: a ``` line inside a ~~~ block
would close it, and a "# comment" after it would read as a heading. In the
stale scanner that could end the Hard constraints exclusion early.
"""
from __future__ import annotations

import re

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


class FenceTracker:
    """Feed lines in order; `skip(line)` is True for fence lines and their contents."""

    def __init__(self) -> None:
        self._open: tuple[str, int] | None = None  # (fence char, run length)

    def skip(self, line: str) -> bool:
        match = _FENCE_RE.match(line)
        if self._open is None:
            if match:
                run = match.group(1)
                self._open = (run[0], len(run))
                return True
            return False
        char, length = self._open
        body = line.strip()
        if body and set(body) == {char} and len(body) >= length:
            self._open = None
        return True
