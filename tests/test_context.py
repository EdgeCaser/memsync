"""Tests for `memsync context`. Fixtures are synthetic: no real project data."""

from __future__ import annotations

import json
import sys

import pytest

from memsync import cli, context
from memsync.config import Config

HOT = """\
<!-- memsync v1 -->

## Hard constraints
- Never deploy the Widget Factory on Fridays
- Gadget Labs invoices require approval

## Memory index
Topics: widget factory deploys, gadget labs billing

## Widget Factory
- Deploys run through the conveyor pipeline
- Conveyor belts are calibrated monthly

## Gadget Labs
- Billing runs on the first of the month
- Invoices go to the finance mailbox
"""

ARCHIVE = """\
# Archive

## Old deploys
Widget Factory deploy notes from the previous conveyor design.

### Rollback drill
Rollback of the conveyor pipeline takes twenty minutes.

#### Rollback checklist
Verify the sprocket inventory before any rollback.

## Unrelated
Lunch menu rotation for the cafeteria.
"""


@pytest.fixture
def cfg(tmp_path):
    root = tmp_path / "sync" / ".claude-memory"
    root.mkdir(parents=True)
    (root / "GLOBAL_MEMORY.md").write_text(HOT, encoding="utf-8")
    (root / "MEMORY_ARCHIVE.md").write_text(ARCHIVE, encoding="utf-8")
    return Config(sync_root=tmp_path / "sync", provider="custom"), root


class Args:
    def __init__(self, task, **kw):
        self.task = task
        self.limit = kw.get("limit", 5)
        self.max_chars = kw.get("max_chars", 800)
        self.json = kw.get("json", False)
        self.no_archive = kw.get("no_archive", False)


# --- tokenizer ---------------------------------------------------------------


def test_tokenize_lowercases_and_drops_stopwords():
    assert context.tokenize("The Codex and the Bluesky bot") == ["codex", "bluesky", "bot"]


def test_tokenize_keeps_hyphenated_words_and_parts():
    assert context.tokenize("pi-gateway host") == ["pi-gateway", "pi", "gateway", "host"]


def test_tokenize_empty_and_punctuation():
    assert context.tokenize("") == []
    assert context.tokenize("... --- !!!") == []


# --- ranking -----------------------------------------------------------------


def _sec(title, body, source=context.SOURCE_ARCHIVE):
    return context.MemorySection(title=title, body=body, source=source)


def test_bm25_obvious_winner_first():
    corpus = [
        _sec("Cafeteria", "lunch menu rotation"),
        _sec("Sprockets", "sprocket inventory and sprocket orders"),
        _sec("Misc", "nothing relevant here"),
    ]
    ranked = context.rank("sprocket inventory", corpus)
    assert [s.title for s, _ in ranked] == ["Sprockets"]


def test_zero_score_sections_never_returned():
    ranked = context.rank("sprocket", [_sec("A", "alpha"), _sec("B", "beta")])
    assert ranked == []


def test_title_boost_beats_body_only_match():
    corpus = [
        _sec("Sprocket", "details"),
        _sec("Other", "sprocket details"),
        _sec("Filler", "nothing at all"),
    ]
    ranked = context.rank("sprocket", corpus)
    assert ranked[0][0].title == "Sprocket"


def test_hot_boost_beats_identical_archive():
    corpus = [
        _sec("Same", "sprocket inventory", source=context.SOURCE_ARCHIVE),
        _sec("Same", "sprocket inventory", source=context.SOURCE_HOT),
        _sec("Filler", "nothing at all"),
    ]
    ranked = context.rank("sprocket", corpus)
    assert ranked[0][0].source == context.SOURCE_HOT
    assert ranked[0][1] == pytest.approx(ranked[1][1] * context.HOT_BOOST)


def test_ties_break_on_source_then_title():
    corpus = [
        _sec("B", "sprocket", source=context.SOURCE_ARCHIVE),
        _sec("A", "sprocket", source=context.SOURCE_ARCHIVE),
        _sec("Filler", "nothing at all"),
    ]
    ranked = context.rank("sprocket", corpus)
    assert [s.title for s, _ in ranked] == ["A", "B"]


def test_empty_query_returns_nothing():
    assert context.rank("the and of", [_sec("A", "alpha")]) == []


# --- corpus ------------------------------------------------------------------


def test_constraints_and_memory_index_never_returned():
    hits = context.search("deploy widget factory gadget labs invoices topics", HOT)
    titles = {h.title for h in hits}
    assert "Hard constraints" not in titles
    assert "Memory index" not in titles
    assert "Widget Factory" in titles


def test_archive_split_across_heading_levels():
    titles = [s.title for s in context.archive_sections(ARCHIVE)]
    assert titles == ["Archive", "Old deploys", "Rollback drill", "Rollback checklist", "Unrelated"]
    by_title = {s.title: s.body for s in context.archive_sections(ARCHIVE)}
    # Parent section runs to the next heading of the same or higher level.
    assert "Rollback checklist" in by_title["Old deploys"]
    assert "Lunch menu" not in by_title["Old deploys"]
    # Deepest level stops at the next same-or-higher heading.
    assert by_title["Rollback checklist"] == "Verify the sprocket inventory before any rollback."


def test_archive_ignores_hash_lines_inside_code_fences():
    """A '# comment' in a fenced shell snippet must not start a new section."""
    text = (
        "## Gadget Labs deploy\n"
        "Steps we used:\n"
        "```bash\n"
        "# restart the sprocket service\n"
        "systemctl restart sprocket\n"
        "```\n"
        "Worked first time.\n"
    )
    sections = context.archive_sections(text)
    assert [s.title for s in sections] == ["Gadget Labs deploy"]
    assert "Worked first time." in sections[0].body


def test_archive_backtick_line_inside_tilde_fence_stays_in_fence():
    text = (
        "## Gadget Labs deploy\n"
        "~~~markdown\n"
        "```\n"
        "# restart the sprocket service\n"
        "~~~\n"
        "Worked first time.\n"
    )
    sections = context.archive_sections(text)
    assert [s.title for s in sections] == ["Gadget Labs deploy"]
    assert "Worked first time." in sections[0].body


def test_archive_sections_skip_empty_bodies():
    assert context.archive_sections("## Empty\n\n## Full\ntext\n") == [
        _sec("Full", "text")
    ]


# --- truncation --------------------------------------------------------------


def test_truncate_on_word_boundary():
    out = context.truncate("alpha beta gamma delta", 12)
    assert out == "alpha beta ..."


def test_truncate_short_text_untouched():
    assert context.truncate("short text", 100) == "short text"


# --- CLI ---------------------------------------------------------------------


def test_cli_text_output(cfg, capsys):
    config, _ = cfg
    code = cli.cmd_context(Args("widget factory conveyor"), config)
    out = capsys.readouterr().out
    assert code == 0
    assert "## Widget Factory  [hot, score" in out
    assert "conveyor pipeline" in out


def test_cli_json_shape_and_clean_stdout(cfg, capsys):
    config, _ = cfg
    code = cli.cmd_context(Args("rollback conveyor", json=True), config)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 0
    assert payload["task"] == "rollback conveyor"
    assert payload["results"]
    assert set(payload["results"][0]) == {"title", "source", "score", "snippet"}
    assert isinstance(payload["results"][0]["score"], float)


def test_cli_no_archive(cfg, capsys):
    config, _ = cfg
    cli.cmd_context(Args("rollback sprocket", json=True, no_archive=True), config)
    assert json.loads(capsys.readouterr().out)["results"] == []
    cli.cmd_context(Args("rollback sprocket", json=True), config)
    assert json.loads(capsys.readouterr().out)["results"]


def test_cli_limit(cfg, capsys):
    config, _ = cfg
    cli.cmd_context(Args("rollback conveyor pipeline deploy", json=True, limit=1), config)
    assert len(json.loads(capsys.readouterr().out)["results"]) == 1


def test_cli_max_chars(cfg, capsys):
    config, _ = cfg
    cli.cmd_context(Args("conveyor", json=True, max_chars=15), config)
    for result in json.loads(capsys.readouterr().out)["results"]:
        assert len(result["snippet"]) <= 15 + len(" ...")


def test_cli_no_match_exits_zero_with_empty_results(cfg, capsys):
    config, _ = cfg
    assert cli.cmd_context(Args("zzzqqq", json=True), config) == 0
    assert json.loads(capsys.readouterr().out) == {"task": "zzzqqq", "results": []}


def test_cli_missing_archive_is_fine(cfg, capsys):
    config, root = cfg
    (root / "MEMORY_ARCHIVE.md").unlink()
    assert cli.cmd_context(Args("conveyor", json=True), config) == 0
    captured = capsys.readouterr()
    assert "No archive yet" in captured.err
    assert json.loads(captured.out)["results"]


def test_cli_missing_memory_dir_exits_2(tmp_path, capsys):
    config = Config(sync_root=tmp_path / "nowhere", provider="custom")
    assert cli.cmd_context(Args("anything"), config) == 2


def test_cli_missing_global_memory_exits_2(cfg, capsys):
    config, root = cfg
    (root / "GLOBAL_MEMORY.md").unlink()
    assert cli.cmd_context(Args("anything"), config) == 2


def test_context_never_touches_store_sync(cfg, monkeypatch, capsys):
    config, _ = cfg
    config.git_enabled = True
    config.git_autosync = True
    calls: list[str] = []
    monkeypatch.setattr(cli, "_snapshot_store", lambda *a, **k: calls.append("snapshot"))
    from memsync import store

    for name in ("autosync", "pull_before_write"):
        monkeypatch.setattr(store, name, lambda *a, _n=name, **k: calls.append(_n) or [])
    monkeypatch.setattr(Config, "load", classmethod(lambda cls: config))
    monkeypatch.setattr(sys, "argv", ["memsync", "context", "conveyor"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls == []
    assert "context" not in cli._STORE_WRITERS
