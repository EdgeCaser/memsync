"""
Report hot-layer memory entries that have not changed in a long time.

This is a report only. It reads GLOBAL_MEMORY.md (and, for ages, git history)
and never writes anything, so a human can confirm or prune what it lists.

Scope is the bullets of GLOBAL_MEMORY.md. Two sections are never inspected:

  Hard constraints   append-only safety rules; not reported, not aged
  Memory index       a pointer block that projection generates into the core

Age of a bullet comes from the first source that works:

  git     `git blame --line-porcelain` committer time for the line
  text    the latest YYYY-MM-DD date written in the bullet itself
  none    reported as undated; an age is never guessed

Git age is the age of the last commit that touched the line. A bulk reformat
or a whitespace-only commit resets it, which is the reason the source is
recorded on every entry.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

GIT_TIMEOUT_SECONDS = 15
_SECONDS_PER_DAY = 86400

SOURCE_GIT = "git"
SOURCE_TEXT = "text"
SOURCE_NONE = "undated"

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_EXCLUDED_TITLE_RE = re.compile(r"^(hard constraints|constraints|memory index)$", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
_BLAME_HEADER_RE = re.compile(r"^[0-9a-f]{40} \d+ (\d+)")
_NO_SECTION = "(no section)"


@dataclass
class Entry:
    """One bullet, with its section and where its age came from."""

    section: str
    text: str
    age_days: int | None
    source: str


@dataclass
class StaleReport:
    """Result of one stale scan."""

    threshold_days: int
    stale: list[Entry] = field(default_factory=list)
    undated: list[Entry] = field(default_factory=list)
    checked: int = 0

    def to_json_dict(self) -> dict[str, object]:
        """The documented --json shape."""
        return {
            "threshold_days": self.threshold_days,
            "stale": [
                {"section": e.section, "text": e.text, "age_days": e.age_days, "source": e.source}
                for e in self.stale
            ],
            "undated": [
                {"section": e.section, "text": e.text, "age_days": None, "source": e.source}
                for e in self.undated
            ],
            "checked": self.checked,
        }


def scan_bullets(text: str) -> list[tuple[int, str, str]]:
    """
    Return (line_number, section_title, bullet_text) for every in-scope bullet.

    Line numbers are 1-based. An excluded heading excludes everything beneath
    it, subsections included, until a heading of the same or a higher level.
    """
    found: list[tuple[int, str, str]] = []
    section = _NO_SECTION
    excluded_level: int | None = None
    in_fence = False

    for number, raw in enumerate(text.split("\n"), start=1):
        line = raw.rstrip("\r")
        # A "# comment" inside a fenced code block is not a heading. Treating
        # it as one could end the Hard constraints exclusion early and report
        # constraint bullets as stale, which must never happen.
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2)
            if excluded_level is not None and level <= excluded_level:
                excluded_level = None
            if excluded_level is None and _EXCLUDED_TITLE_RE.match(title):
                excluded_level = level
            section = title
            continue
        if excluded_level is not None:
            continue
        stripped = line.lstrip()
        if stripped.startswith(("- ", "* ")):
            found.append((number, section, stripped[2:].strip()))
    return found


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    """Run git without a shell and with a timeout; None if it cannot run."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
            env=_git_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git_env() -> dict[str, str]:
    """Environment for read-only git calls: no optional index lock refresh."""
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def blame_commit_times(memory_file: Path) -> dict[int, int] | None:
    """
    Map 1-based line number to committer time (epoch seconds) via git blame.

    Returns None when the file is not in a git work tree, is untracked, or git
    cannot run, so the caller falls back to the next age source. Lines that
    are not committed yet carry the current time.
    """
    cwd = memory_file.parent
    inside = _git(["rev-parse", "--is-inside-work-tree"], cwd)
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return None
    blame = _git(["blame", "--line-porcelain", "--", memory_file.name], cwd)
    if blame is None or blame.returncode != 0:
        return None

    times: dict[int, int] = {}
    current: int | None = None
    for line in blame.stdout.split("\n"):
        header = _BLAME_HEADER_RE.match(line)
        if header:
            current = int(header.group(1))
        elif line.startswith("committer-time ") and current is not None:
            try:
                times[current] = int(line.split(" ", 1)[1])
            except ValueError:
                return None
    return times or None


def latest_text_date(text: str) -> date | None:
    """The latest valid ISO date written in text, or None."""
    latest: date | None = None
    for match in _ISO_DATE_RE.findall(text):
        try:
            parsed = date.fromisoformat(match)
        except ValueError:
            continue
        if latest is None or parsed > latest:
            latest = parsed
    return latest


def find_stale(memory_file: Path, days: int, now: float | None = None) -> StaleReport:
    """
    Scan memory_file and return the entries unchanged for `days` or more.

    Raises OSError if the file cannot be read. Within the report, stale entries
    are sorted oldest first.
    """
    now_ts = time.time() if now is None else now
    text = memory_file.read_text(encoding="utf-8")
    bullets = scan_bullets(text)
    blame = blame_commit_times(memory_file) if bullets else None
    today = datetime.fromtimestamp(now_ts, tz=UTC).date()

    report = StaleReport(threshold_days=days, checked=len(bullets))
    for number, section, body in bullets:
        age: int | None = None
        source = SOURCE_NONE
        if blame is not None and number in blame:
            age = max(0, int((now_ts - blame[number]) // _SECONDS_PER_DAY))
            source = SOURCE_GIT
        else:
            written = latest_text_date(body)
            if written is not None:
                age = max(0, (today - written).days)
                source = SOURCE_TEXT
        entry = Entry(section=section, text=body, age_days=age, source=source)
        if age is None:
            report.undated.append(entry)
        elif age >= days:
            report.stale.append(entry)

    report.stale.sort(key=lambda e: e.age_days or 0, reverse=True)
    return report


def truncate(text: str, limit: int = 120) -> str:
    """Shorten text to limit characters, marking the cut."""
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def format_report(report: StaleReport) -> str:
    """Human-readable report: grouped by section, oldest first."""
    lines: list[str] = []
    if not report.stale:
        lines.append(
            f"No entries unchanged for {report.threshold_days}+ days "
            f"({report.checked} checked)."
        )
    else:
        lines.append(
            f"{len(report.stale)} of {report.checked} entries unchanged for "
            f"{report.threshold_days}+ days:"
        )
        by_section: dict[str, list[Entry]] = {}
        for entry in report.stale:
            by_section.setdefault(entry.section, []).append(entry)
        for section, entries in by_section.items():
            lines.append("")
            lines.append(f"{section}")
            for entry in entries:
                lines.append(f"  {entry.age_days}d  [{entry.source}]  {truncate(entry.text)}")
    if report.undated:
        lines.append("")
        lines.append(f"Undated ({len(report.undated)}, no git history or date in the text):")
        for entry in report.undated:
            lines.append(f"  [{entry.section}]  {truncate(entry.text)}")
    return "\n".join(lines)


def doctor_summary(memory_file: Path, days: int) -> str:
    """One informational line for `memsync doctor`; never raises for I/O problems."""
    try:
        report = find_stale(memory_file, days)
    except (OSError, ValueError) as exc:
        return f"Stale entries: could not be computed ({type(exc).__name__})"
    return (
        f"Stale entries: {len(report.stale)} unchanged in {days}+ days "
        "(run: memsync stale)"
    )
