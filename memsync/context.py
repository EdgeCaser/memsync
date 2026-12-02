"""
Deterministic retrieval over the memory store.

`memsync context "<task>"` returns the memory sections most relevant to a task.
It is for agents that cannot load a skill (Codex, for one) and for humans. It
uses no model and no network, so it costs nothing to run.

The corpus is the hot layer (GLOBAL_MEMORY.md) plus the cold layer
(MEMORY_ARCHIVE.md). The hard constraints and the memory index are left out of
the hot layer because they are resident in every session already. Ranking is
BM25 with title matches boosted and a small preference for hot sections.

Everything here is pure: text in, ranked hits out. File reading and printing
belong to the CLI.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

from memsync.projection import Section, split_sections

SOURCE_HOT = "hot"
SOURCE_ARCHIVE = "archive"

BM25_K1 = 1.5
BM25_B = 0.75
TITLE_WEIGHT = 3
HOT_BOOST = 1.2

DEFAULT_LIMIT = 5
DEFAULT_MAX_CHARS = 800

# Sections that are always resident in the agent context, so returning them is noise.
_EXCLUDED_HOT_TITLES = frozenset({"hard constraints", "constraints", "memory index"})

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")

STOPWORDS = frozenset(
    """
    a an and are as at be been but by can did do does for from had has have how
    i if in into is it its of on or our so such that the their then there these
    they this to was we were what when where which who will with you your
    """.split()
)


@dataclass(frozen=True)
class MemorySection:
    """One retrievable unit: a heading and the text beneath it."""

    title: str
    body: str
    source: str


@dataclass(frozen=True)
class Hit:
    title: str
    source: str
    score: float
    snippet: str


def tokenize(text: str) -> list[str]:
    """
    Lowercase alphanumeric tokens with stopwords removed.

    A hyphenated or underscored word such as "pi-gateway" yields the whole word
    and its parts, so a query for "gateway" and a query for "pi-gateway" both
    find it.
    """
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text.lower()):
        parts = re.split(r"[-_]", raw)
        candidates = [raw, *parts] if len(parts) > 1 else [raw]
        tokens.extend(t for t in candidates if t not in STOPWORDS)
    return tokens


def hot_sections(text: str) -> list[MemorySection]:
    """Sections of GLOBAL_MEMORY.md, minus the always-resident ones."""
    _, sections = split_sections(text)
    return [
        MemorySection(title=s.title, body=_body_text(s), source=SOURCE_HOT)
        for s in sections
        if not _is_excluded_hot(s) and _body_text(s)
    ]


def archive_sections(text: str) -> list[MemorySection]:
    """
    Sections of MEMORY_ARCHIVE.md. A section is a heading plus everything up to
    the next heading of the same or a higher level, so a parent section includes
    its subsections.
    """
    headings: list[tuple[int, int, str]] = []  # (line index, level, title)
    lines = text.splitlines()
    in_fence = False
    for index, line in enumerate(lines):
        # A "# comment" inside a fenced code block is not a heading. Archived
        # sessions often quote shell snippets, and splitting there would cut
        # a section in half.
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING_RE.match(line)
        if match:
            headings.append((index, len(match.group(1)), match.group(2)))

    results: list[MemorySection] = []
    for pos, (start, level, title) in enumerate(headings):
        end = len(lines)
        for later_start, later_level, _ in headings[pos + 1 :]:
            if later_level <= level:
                end = later_start
                break
        body = "\n".join(lines[start + 1 : end]).strip()
        if body:
            results.append(MemorySection(title=title, body=body, source=SOURCE_ARCHIVE))
    return results


def rank(task: str, corpus: list[MemorySection]) -> list[tuple[MemorySection, float]]:
    """
    Score every section against the task with BM25 and return the matches,
    best first. Zero-score sections are dropped. Ties break on source, then title.
    """
    query = set(tokenize(task))
    if not query or not corpus:
        return []

    docs = [_doc_terms(s) for s in corpus]
    lengths = [sum(d.values()) for d in docs]
    avg_len = (sum(lengths) / len(lengths)) or 1.0
    n_docs = len(corpus)
    doc_freq = {t: sum(1 for d in docs if t in d) for t in query}

    scored: list[tuple[MemorySection, float]] = []
    for section, terms, length in zip(corpus, docs, lengths, strict=True):
        score = 0.0
        for term in query:
            freq = terms.get(term, 0)
            if not freq:
                continue
            n = doc_freq[term]
            idf = math.log(1 + (n_docs - n + 0.5) / (n + 0.5))
            norm = freq + BM25_K1 * (1 - BM25_B + BM25_B * length / avg_len)
            score += idf * freq * (BM25_K1 + 1) / norm
        if score <= 0:
            continue
        if section.source == SOURCE_HOT:
            score *= HOT_BOOST
        scored.append((section, score))

    scored.sort(key=lambda pair: (-pair[1], pair[0].source, pair[0].title))
    return scored


def truncate(text: str, max_chars: int) -> str:
    """Cut text to max_chars on a word boundary, marking the cut with an ellipsis."""
    text = text.strip()
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    if not text[max_chars].isspace():
        head, sep, _ = cut.rpartition(" ")
        cut = head if sep and head else cut
    return cut.rstrip() + " ..."


def search(
    task: str,
    hot_text: str,
    archive_text: str | None = None,
    *,
    limit: int = DEFAULT_LIMIT,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> list[Hit]:
    """Rank the hot layer (and the archive, when given) against a task."""
    corpus = hot_sections(hot_text)
    if archive_text:
        corpus.extend(archive_sections(archive_text))
    ranked = rank(task, corpus)
    limit = max(limit, 0)
    return [
        Hit(
            title=section.title,
            source=section.source,
            score=round(score, 2),
            snippet=truncate(section.body, max_chars),
        )
        for section, score in ranked[:limit]
    ]


def _body_text(section: Section) -> str:
    return "\n".join(section.body).strip()


def _is_excluded_hot(section: Section) -> bool:
    return section.title.strip().lower() in _EXCLUDED_HOT_TITLES


def _doc_terms(section: MemorySection) -> Counter[str]:
    terms: Counter[str] = Counter(tokenize(section.body))
    for token in tokenize(section.title):
        terms[token] += TITLE_WEIGHT
    return terms
