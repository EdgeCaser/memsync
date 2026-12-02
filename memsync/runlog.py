"""
Run outcomes for refresh and harvest, recorded in the existing usage.jsonl.

A nightly harvest on an always-on host exited 1 every night with no reason
recorded anywhere memsync owns: the memory write committed locally, then the
store's git sync failed, and the only trace was a daemon log nobody read. The
fix reuses `usage.append_run` rather than adding a second log, because
usage.jsonl is already in the synced store with `merge=union`, so every
machine's run records reach every other machine through the sync that already
exists. A separate runs file would need its own merge rule and its own
discovery path to give the same answer.

Privacy: reasons carry exception class names and error text only. They never
include transcript or memory content, and each is truncated (see
MAX_REASON_CHARS) because backend error text can embed a CLI's stderr, which
can in turn echo part of a prompt.

Telemetry must never take down the work it measures. Everything that writes
goes through RunRecord.finish(), which swallows and logs any exception.
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_REASON_CHARS = 300
MAX_REASONS = 10

RUN_COMMANDS = ("harvest_run", "refresh_run")
FAILED_OUTCOMES = ("failed", "sync_failed")

# Failures older than this stop failing `doctor`: a machine that was retired
# after one bad night would otherwise fail every check on every other machine
# for as long as its last record sat in the shared log.
DOCTOR_WINDOW_DAYS = 7

_KNOWN_BACKEND_NAMES = (
    "claude_code", "gemini_cli", "gemini", "anthropic", "ollama", "codex",
)


def sanitize_reason(text: object) -> str:
    """One line, whitespace collapsed, capped at MAX_REASON_CHARS."""
    flat = " ".join(str(text).split())
    if len(flat) > MAX_REASON_CHARS:
        flat = flat[: MAX_REASON_CHARS - 3] + "..."
    return flat


def reasons_from_message(message: str) -> list[str]:
    """
    Split a multi-backend failure message into one reason per backend.

    LLMError messages look like "All LLM backends failed:\\n<backend>: <text>"
    with one entry per backend, and an entry's text can itself span lines
    (stderr). Lines that do not start with a known backend name are folded into
    the entry before them, so a backend's error stays one reason.
    """
    lines = [ln for ln in message.splitlines() if ln.strip()]
    if lines and lines[0].rstrip().endswith("failed:"):
        lines = lines[1:]
    starts = re.compile(rf"^(?:{'|'.join(_KNOWN_BACKEND_NAMES)})\b")
    entries: list[str] = []
    for line in lines:
        if starts.match(line.strip()) or not entries:
            entries.append(line.strip())
        else:
            entries[-1] += " " + line.strip()
    return [sanitize_reason(entry) for entry in entries]


def reasons_from_exception(exc: BaseException) -> list[str]:
    """
    Reasons for an exception. Only LLMError is split per backend; anything
    else becomes a single reason of its own text (or its class name if empty).
    """
    from memsync.llm import LLMError

    text = str(exc).strip()
    if isinstance(exc, LLMError) and text:
        parts = reasons_from_message(text)
        if parts:
            return parts[:MAX_REASONS]
    return [sanitize_reason(text or type(exc).__name__)]


def store_ahead_behind(memory_root: Path) -> tuple[int, int] | None:
    """
    (ahead, behind) of HEAD against its upstream, or None if unavailable.

    Read-only, no shell, bounded by a timeout. Uses the last fetched state, so
    it never touches the network. None covers every way this can be
    unanswerable: not a repo, no upstream, no git, a timeout.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(memory_root), "rev-list", "--left-right", "--count",
             "HEAD...@{u}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, check=False,
        )
        if result.returncode != 0:
            return None
        parts = result.stdout.split()
        if len(parts) != 2:
            return None
        return int(parts[0]), int(parts[1])
    except Exception:  # noqa: BLE001 - diagnostics only
        return None


def run_record_only_ahead(memory_root: Path) -> int:
    """
    How many unpushed commits (`@{u}..HEAD`) are nothing but run records.

    A run record commit changes only `usage.jsonl` (at the store root) and has a
    subject of `memsync: <job> run record`. Healthy runs commit locally and let
    the next normal sync push them, so doctor and status need to tell those
    apart from real unpushed work. Read-only, no shell, bounded by a timeout.
    Returns 0 on any error (no repo, no upstream, no git, a timeout), which
    falls back to treating every unpushed commit as real work. A merge commit
    lists no files, so it never counts.
    """
    import os

    try:
        result = subprocess.run(
            ["git", "-C", str(memory_root), "log", "--no-merges", "--name-only",
             "--format=%x01%s", "@{u}..HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
        if result.returncode != 0:
            return 0
        count = 0
        for chunk in result.stdout.split("\x01")[1:]:
            lines = [ln for ln in chunk.splitlines() if ln.strip()]
            if not lines:
                continue
            subject, files = lines[0], lines[1:]
            if (subject.startswith("memsync: ") and subject.endswith(" run record")
                    and files and all(f == "usage.jsonl" for f in files)):
                count += 1
        return count
    except Exception:  # noqa: BLE001 - diagnostics only
        return 0


def commit_hook(run: RunRecord, job: str, git_enabled: bool, remote: bool) -> None:
    """
    Install a post_write hook that commits the run record into the store.

    The record is written after the sync it reports on, so without this every
    run would leave the store dirty. A sync_failed run only commits locally:
    the sync just failed, and repeating it adds nothing. Healthy outcomes (ok,
    no_change) also only commit locally: the record rides along with the next
    normal sync instead of costing its own pull and push. Only a failed run is
    pushed at once, so someone on another machine can see it.
    """
    if not git_enabled:
        return

    def _hook(outcome: str) -> None:
        from memsync import store

        if run.memory_root is None:
            return
        message = f"memsync: {job} run record"
        if outcome in ("sync_failed", "ok", "no_change"):
            store.snapshot(run.memory_root, message)
        else:
            store.autosync(run.memory_root, message, remote=remote)

    run.post_write = _hook


class RunRecord:
    """
    Accumulates what a run did, then writes one `<command>_run` record.

    Callers set fields as they learn them and call finish() exactly once, in a
    `finally`. Outcome is decided there:

      failed       the run itself failed (fail() was called)
      sync_failed  the memory work succeeded but the store's git sync reported
                   an error
      ok           something was written
      no_change    ran cleanly, nothing to write (or deliberately skipped)
    """

    def __init__(
        self, command: str, source: str, memory_root: Path | None = None,
        dry_run: bool = False,
    ) -> None:
        self.command = command
        self.source = source  # "scheduler", "auto" or "manual"
        self.memory_root = memory_root
        self.dry_run = dry_run
        self.started = time.monotonic()
        self.fields: dict[str, object] = {}
        self.changed = False
        self.failed = False
        self.error_class: str | None = None
        self.reasons: list[str] = []
        self.skipped: str | None = None
        self.sync_report: list[tuple[str, str]] = []
        # Called with the outcome after the record is written. Lets the caller
        # commit (and, when sync is healthy, push) the record so the store is
        # left clean: the record is written after the sync it reports on.
        self.post_write: Callable[[str], None] | None = None
        self._finished = False

    def set(self, **fields: object) -> None:
        self.fields.update(fields)

    def fail(
        self,
        exc: BaseException | None = None,
        reasons: list[str] | None = None,
        error_class: str | None = None,
    ) -> None:
        """Mark the run failed. The first failure's class wins; reasons accumulate."""
        self.failed = True
        if exc is not None:
            self.error_class = self.error_class or type(exc).__name__
            self.reasons.extend(reasons_from_exception(exc))
        if reasons:
            self.reasons.extend(sanitize_reason(r) for r in reasons)
        if error_class and not self.error_class:
            self.error_class = error_class

    def skip(self, why: str) -> None:
        self.skipped = sanitize_reason(why)

    def _outcome_and_reasons(self) -> tuple[str, list[str], str | None]:
        if self.failed:
            return "failed", self.reasons, self.error_class
        sync_errors = [text for level, text in self.sync_report if level == "error"]
        if sync_errors:
            return "sync_failed", [sanitize_reason(t) for t in sync_errors], "StoreError"
        return ("ok" if self.changed else "no_change"), [], None

    def finish(self) -> None:
        """Write the record. Never raises, and writes at most once."""
        if self._finished:
            return
        self._finished = True
        try:
            if self.memory_root is None or self.dry_run:
                return
            from memsync.usage import append_run

            outcome, reasons, error_class = self._outcome_and_reasons()
            elapsed = time.monotonic() - self.started
            fields: dict[str, object] = {
                "outcome": outcome,
                "source": self.source,
                "duration_s": round(elapsed, 1),
                "duration_ms": int(elapsed * 1000),
            }
            fields.update(self.fields)
            if self.skipped:
                fields["skipped"] = self.skipped
            if outcome in FAILED_OUTCOMES:
                if error_class:
                    fields["error_class"] = error_class
                fields["reasons"] = (
                    reasons or [f"{outcome} (no detail captured)"]
                )[:MAX_REASONS]
            if outcome == "sync_failed":
                counts = store_ahead_behind(self.memory_root)
                if counts is not None:
                    fields["ahead"], fields["behind"] = counts
            append_run(self.memory_root, self.command, **fields)
            if self.post_write is not None:
                self.post_write(outcome)
        except Exception:  # noqa: BLE001
            logger.exception("could not record %s run outcome", self.command)


# ---------------------------------------------------------------------------
# Reading records back (status, doctor)
# ---------------------------------------------------------------------------


def _parse_ts(raw: object) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(raw))
    except (ValueError, TypeError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def latest_runs(entries: list[dict]) -> list[dict]:
    """
    The most recent run record per (machine, command), sorted for display.

    Each returned dict is the original record plus a parsed `_ts` datetime.
    Records with no parseable timestamp are ignored.
    """
    latest: dict[tuple[str, str], dict] = {}
    for entry in entries:
        command = entry.get("command")
        if command not in RUN_COMMANDS:
            continue
        ts = _parse_ts(entry.get("ts"))
        if ts is None:
            continue
        key = (str(entry.get("machine", "unknown")), str(command))
        current = latest.get(key)
        if current is None or ts >= current["_ts"]:
            latest[key] = {**entry, "_ts": ts}
    return [latest[key] for key in sorted(latest)]


def format_age(ts: datetime, now: datetime | None = None) -> str:
    hours = ((now or datetime.now(UTC)) - ts).total_seconds() / 3600
    if hours < 1:
        return f"{max(hours * 60, 0):.0f}m ago"
    if hours < 48:
        return f"{hours:.0f}h ago"
    return f"{hours / 24:.0f} days ago"


def format_last_runs(entries: list[dict], now: datetime | None = None) -> list[str]:
    """Lines for the `status` "Last runs:" block; empty list if no records."""
    runs = latest_runs(entries)
    if not runs:
        return []
    lines = ["Last runs:"]
    for run in runs:
        local = run["_ts"].astimezone()
        command = str(run["command"]).removesuffix("_run")
        outcome = run.get("outcome", "unrecorded")
        lines.append(
            f"  {run.get('machine', 'unknown'):<18} {command:<8} {outcome:<12} "
            f"{local:%Y-%m-%d %H:%M} ({format_age(run['_ts'], now)})"
        )
    return lines


def recent_runs_verdict(
    entries: list[dict], now: datetime | None = None
) -> tuple[bool, str]:
    """
    Doctor verdict on the latest scheduled or auto run per machine and command.

    Manual runs are ignored (someone is watching them and can read the error),
    as are records from before outcomes were recorded, so an existing install
    with no outcome data passes rather than starting to fail.
    """
    now = now or datetime.now(UTC)
    considered = [
        run for run in latest_runs(
            [e for e in entries if e.get("outcome") and e.get("source") != "manual"]
        )
        if (now - run["_ts"]).days < DOCTOR_WINDOW_DAYS
    ]
    if not considered:
        return True, "no run records yet"
    for run in considered:
        if run.get("outcome") in FAILED_OUTCOMES:
            reasons = run.get("reasons") or []
            first = reasons[0] if reasons else run.get("error_class", "no detail")
            command = str(run["command"]).removesuffix("_run")
            return False, (
                f"{run.get('machine', 'unknown')} {command} {run['outcome']} "
                f"{format_age(run['_ts'], now)}: {sanitize_reason(first)}"
            )
    return True, f"{len(considered)} machine/command pair(s), latest runs all ok"
