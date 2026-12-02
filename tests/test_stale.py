"""Tests for `memsync stale`. Fixtures are synthetic (Widget Factory), never real data."""

from __future__ import annotations

import json
import os
import subprocess
import time
import tomllib
from argparse import Namespace
from pathlib import Path

import pytest

from memsync import stale
from memsync.cli import (
    _STORE_WRITERS,
    build_parser,
    cmd_config_set,
    cmd_doctor,
    cmd_stale,
)
from memsync.config import Config

DAY = 86400


def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):  # pragma: no cover
        return False
    return True


needs_git = pytest.mark.skipif(not _git_available(), reason="git not installed")

MEMORY = """\
# Global Memory

## Hard constraints
- Never ship the Widget Factory build without a backup (2019-01-01)
- Always run the Widget Factory checks first

### Sub rule
- Nested constraint bullet (2019-01-02)

## Memory index
- Widget Factory topic pointer (2019-01-03)

## Current projects
### Widget Factory
- Old widget fact written 2020-05-01
- Fresh widget fact written TODAY
- Undated widget fact

### Gadget Line
* Gadget fact from 2021-02-03 and revisited 2021-03-04
"""


def _write(tmp_path: Path, text: str = MEMORY) -> Path:
    path = tmp_path / "GLOBAL_MEMORY.md"
    path.write_text(text, encoding="utf-8")
    return path


def _today_text(text: str) -> str:
    return text.replace("TODAY", time.strftime("%Y-%m-%d", time.gmtime()))


def _git(repo: Path, *args: str, date: str | None = None) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(repo), env=env, check=True, capture_output=True,
    )


def _args(**kwargs) -> Namespace:
    return Namespace(**{"days": None, "json": False, **kwargs})


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------

class TestScope:
    def test_constraints_never_reported_even_when_ancient(self, tmp_path):
        path = _write(tmp_path)
        report = stale.find_stale(path, 1)
        reported = [e.text for e in report.stale + report.undated]
        assert not any("backup" in t or "checks first" in t for t in reported)
        assert not any("Nested constraint" in t for t in reported)

    def test_constraints_not_even_counted(self, tmp_path):
        path = _write(tmp_path)
        report = stale.find_stale(path, 1)
        # Only the 4 bullets under Current projects are in scope.
        assert report.checked == 4

    def test_memory_index_excluded(self, tmp_path):
        report = stale.find_stale(_write(tmp_path), 1)
        assert not any("pointer" in e.text for e in report.stale + report.undated)

    def test_code_fence_comment_does_not_end_constraints_exclusion(self):
        """A '# comment' in a fenced snippet inside the constraints must not
        read as a heading; if it did, later constraint bullets would leak."""
        text = (
            "## Hard constraints\n"
            "- Always run the sprocket check first (2020-01-01)\n"
            "```bash\n"
            "# example\n"
            "sprocket check\n"
            "```\n"
            "- Never skip the Widget Factory backup (2020-01-01)\n"
            "\n"
            "## Current projects\n"
            "- Gadget Line launch (2020-01-01)\n"
        )
        bullets = stale.scan_bullets(text)
        assert [body for _, _, body in bullets] == ["Gadget Line launch (2020-01-01)"]

    def test_backtick_line_inside_tilde_fence_does_not_close_it(self):
        """A ``` line inside a ~~~ block is content, not a closing fence. If it
        closed the block, the '# example' after it would read as a heading and
        end the constraints exclusion, leaking the constraint bullet below."""
        text = (
            "## Hard constraints\n"
            "~~~markdown\n"
            "```\n"
            "# example\n"
            "~~~\n"
            "- Never skip the Widget Factory backup (2020-01-01)\n"
            "\n"
            "## Current projects\n"
            "- Gadget Line launch (2020-01-01)\n"
        )
        bullets = stale.scan_bullets(text)
        assert [body for _, _, body in bullets] == ["Gadget Line launch (2020-01-01)"]

    def test_shorter_fence_does_not_close_longer_one(self):
        text = (
            "## Hard constraints\n"
            "````\n"
            "```\n"
            "# example\n"
            "````\n"
            "- Never skip the Widget Factory backup (2020-01-01)\n"
            "## Current projects\n"
            "- Gadget Line launch (2020-01-01)\n"
        )
        bullets = stale.scan_bullets(text)
        assert [body for _, _, body in bullets] == ["Gadget Line launch (2020-01-01)"]

    def test_exclusion_ends_at_next_same_level_heading(self):
        bullets = stale.scan_bullets(MEMORY)
        sections = {section for _, section, _ in bullets}
        assert sections == {"Widget Factory", "Gadget Line"}

    def test_both_bullet_markers_and_indent(self):
        found = stale.scan_bullets("## A\n- one\n  * two\nplain\n")
        assert [text for _, _, text in found] == ["one", "two"]


# ---------------------------------------------------------------------------
# Age sources
# ---------------------------------------------------------------------------

class TestTextFallback:
    def test_text_date_used_when_not_a_git_repo(self, tmp_path, monkeypatch):
        monkeypatch.setattr(stale, "blame_commit_times", lambda _p: None)
        path = _write(tmp_path, _today_text(MEMORY))
        report = stale.find_stale(path, 90)
        texts = {e.text: e for e in report.stale}
        old = next(e for t, e in texts.items() if "Old widget" in t)
        assert old.source == "text"
        assert old.age_days > 90
        assert not any("Fresh widget" in t for t in texts)

    def test_latest_date_in_bullet_wins(self, tmp_path, monkeypatch):
        monkeypatch.setattr(stale, "blame_commit_times", lambda _p: None)
        report = stale.find_stale(_write(tmp_path), 90)
        gadget = next(e for e in report.stale if "Gadget" in e.text)
        expected = (
            time.time() - time.mktime(time.strptime("2021-03-04", "%Y-%m-%d"))
        ) // DAY
        assert abs(gadget.age_days - expected) <= 1

    def test_invalid_date_ignored(self):
        assert stale.latest_text_date("odd 2021-13-45 value") is None

    def test_undated_bucket(self, tmp_path, monkeypatch):
        monkeypatch.setattr(stale, "blame_commit_times", lambda _p: None)
        report = stale.find_stale(_write(tmp_path, _today_text(MEMORY)), 90)
        assert [e.text for e in report.undated] == ["Undated widget fact"]
        assert report.undated[0].age_days is None
        assert report.undated[0].source == "undated"
        assert all(e.text != "Undated widget fact" for e in report.stale)


@needs_git
class TestGitBlame:
    def test_old_commit_is_stale_and_uncommitted_line_is_today(self, tmp_path):
        repo = tmp_path / "store"
        repo.mkdir()
        _git(repo, "init", "-q")
        path = repo / "GLOBAL_MEMORY.md"
        path.write_text(
            "## Widget Factory\n- Committed long ago\n- Also committed long ago\n",
            encoding="utf-8",
        )
        _git(repo, "add", "GLOBAL_MEMORY.md")
        _git(repo, "commit", "-q", "-m", "seed", date="2020-01-01T00:00:00+0000")
        with path.open("a", encoding="utf-8") as fh:
            fh.write("- Added just now and uncommitted\n")

        report = stale.find_stale(path, 90)

        assert [e.text for e in report.stale] == [
            "Committed long ago",
            "Also committed long ago",
        ]
        assert all(e.source == "git" and e.age_days > 1000 for e in report.stale)
        assert report.checked == 3
        assert report.undated == []

    def test_git_beats_text_date(self, tmp_path):
        repo = tmp_path / "store"
        repo.mkdir()
        _git(repo, "init", "-q")
        path = repo / "GLOBAL_MEMORY.md"
        path.write_text("## A\n- Fact dated 2030-01-01\n", encoding="utf-8")
        _git(repo, "add", "GLOBAL_MEMORY.md")
        _git(repo, "commit", "-q", "-m", "seed", date="2020-01-01T00:00:00+0000")
        report = stale.find_stale(path, 90)
        assert report.stale[0].source == "git"

    def test_untracked_file_in_repo_falls_back(self, tmp_path):
        repo = tmp_path / "store"
        repo.mkdir()
        _git(repo, "init", "-q")
        path = repo / "GLOBAL_MEMORY.md"
        path.write_text("## A\n- Fact from 2020-01-01\n- Nothing dated\n", encoding="utf-8")
        report = stale.find_stale(path, 90)
        assert report.stale[0].source == "text"
        assert len(report.undated) == 1

    def test_constraints_stay_out_of_git_report(self, tmp_path):
        repo = tmp_path / "store"
        repo.mkdir()
        _git(repo, "init", "-q")
        path = repo / "GLOBAL_MEMORY.md"
        path.write_text(MEMORY, encoding="utf-8")
        _git(repo, "add", "GLOBAL_MEMORY.md")
        _git(repo, "commit", "-q", "-m", "seed", date="2020-01-01T00:00:00+0000")
        report = stale.find_stale(path, 1)
        assert not any("backup" in e.text for e in report.stale)

    def test_missing_git_falls_back(self, tmp_path, monkeypatch):
        def boom(*_a, **_k):
            raise FileNotFoundError("git")

        monkeypatch.setattr(stale.subprocess, "run", boom)
        assert stale.blame_commit_times(_write(tmp_path)) is None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@pytest.fixture
def stale_config(tmp_config, monkeypatch):
    config, tmp_path = tmp_config
    monkeypatch.setattr(stale, "blame_commit_times", lambda _p: None)
    memory = config.sync_root / ".claude-memory" / "GLOBAL_MEMORY.md"
    memory.write_text(_today_text(MEMORY), encoding="utf-8")
    return config, tmp_path


class TestCli:
    def test_registered(self):
        args = build_parser().parse_args(["stale", "--days", "30", "--json"])
        assert args.func is cmd_stale
        assert args.days == 30
        assert args.json is True

    def test_json_shape_and_clean_stdout(self, stale_config, capsys):
        config, _ = stale_config
        assert cmd_stale(_args(json=True), config) == 0
        out = capsys.readouterr()
        data = json.loads(out.out)
        assert set(data) == {"threshold_days", "stale", "undated", "checked"}
        assert data["threshold_days"] == 90
        assert data["checked"] == 4
        assert set(data["stale"][0]) == {"section", "text", "age_days", "source"}
        assert data["stale"][0]["age_days"] >= data["stale"][-1]["age_days"]
        assert [u["text"] for u in data["undated"]] == ["Undated widget fact"]
        assert out.err == ""

    def test_text_output(self, stale_config, capsys):
        config, _ = stale_config
        assert cmd_stale(_args(), config) == 0
        out = capsys.readouterr().out
        assert "Widget Factory" in out
        assert "[text]" in out
        assert "Undated (1" in out
        assert "backup" not in out

    def test_days_flag_overrides_config(self, stale_config, capsys):
        config, _ = stale_config
        cmd_stale(_args(days=100000, json=True), config)
        data = json.loads(capsys.readouterr().out)
        assert data["threshold_days"] == 100000
        assert data["stale"] == []

    def test_config_default_used(self, stale_config, capsys):
        config, _ = stale_config
        config.stale_days = 5000
        cmd_stale(_args(json=True), config)
        assert json.loads(capsys.readouterr().out)["threshold_days"] == 5000

    def test_exit_0_when_nothing_stale(self, stale_config, capsys):
        config, _ = stale_config
        assert cmd_stale(_args(days=100000), config) == 0
        assert "No entries" in capsys.readouterr().out

    def test_missing_memory_file_exits_2(self, tmp_config, capsys):
        config, _ = tmp_config
        assert cmd_stale(_args(), config) == 2
        assert capsys.readouterr().out == ""

    def test_missing_memory_dir_exits_2(self, tmp_path, capsys):
        config = Config(provider="custom", sync_root=tmp_path / "nope")
        assert cmd_stale(_args(), config) == 2

    def test_never_modifies_the_file(self, stale_config):
        config, _ = stale_config
        path = config.sync_root / ".claude-memory" / "GLOBAL_MEMORY.md"
        before = path.read_bytes()
        cmd_stale(_args(), config)
        assert path.read_bytes() == before

    def test_stale_is_not_a_store_writer(self):
        assert "stale" not in _STORE_WRITERS

    def test_main_never_snapshots(self, stale_config, monkeypatch):
        config, _ = stale_config
        config.git_enabled = True

        def forbidden(*_a, **_k):
            raise AssertionError("stale must not snapshot or sync the store")

        monkeypatch.setattr("memsync.cli._snapshot_store", forbidden)
        monkeypatch.setattr("memsync.store.autosync", forbidden)
        monkeypatch.setattr("memsync.cli.Config.load", classmethod(lambda cls: config))
        monkeypatch.setattr("sys.argv", ["memsync", "stale", "--json"])
        from memsync.cli import main

        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class TestConfig:
    def test_default(self):
        assert Config().stale_days == 90

    def test_round_trip_through_toml(self):
        text = Config(stale_days=45)._to_toml()
        parsed = tomllib.loads(text)
        assert parsed["core"]["stale_days"] == 45
        assert Config._from_dict(parsed).stale_days == 45

    def test_missing_key_defaults(self):
        assert Config._from_dict({"core": {}}).stale_days == 90

    def test_config_set_valid(self, tmp_config, monkeypatch):
        config, tmp_path = tmp_config
        monkeypatch.setattr("memsync.cli.get_config_path", lambda: tmp_path / "config.toml")
        saved: list[Config] = []
        monkeypatch.setattr(Config, "save", lambda self: saved.append(self))
        rc = cmd_config_set(Namespace(key="stale_days", value="30"), config)
        assert rc == 0
        assert saved[0].stale_days == 30

    @pytest.mark.parametrize("bad", ["abc", "0", "-5", "1.5"])
    def test_config_set_rejects_bad_values(self, tmp_config, bad, capsys):
        config, _ = tmp_config
        assert cmd_config_set(Namespace(key="stale_days", value=bad), config) == 1
        assert "stale_days" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------

class TestDoctor:
    def _prepare(self, memory_file, monkeypatch, content=None):
        config, tmp_path, global_memory = memory_file
        from memsync.claude_md import sync_targets

        if content is not None:
            global_memory.write_text(content, encoding="utf-8")

        config.claude_md_target.parent.mkdir(parents=True, exist_ok=True)
        sync_targets(
            global_memory,
            [("CLAUDE.md", config.claude_md_target), ("AGENTS.md", config.codex_agents_target)],
        )
        monkeypatch.setattr("memsync.cli.get_config_path", lambda: tmp_path / "config.toml")
        (tmp_path / "config.toml").write_text("[core]\n", encoding="utf-8")
        monkeypatch.setattr("memsync.cli._PID_FILE", tmp_path / "nonexistent.pid")
        monkeypatch.setattr(
            "memsync.cli._check_backend_readiness",
            lambda backend, _config: (backend == "claude_code", f"{backend} ready"),
        )
        monkeypatch.setattr(stale, "blame_commit_times", lambda _p: None)
        return config, global_memory

    def test_line_is_printed_and_exit_code_unchanged(self, memory_file, monkeypatch, capsys):
        config, _ = self._prepare(
            memory_file,
            monkeypatch,
            "## Widget Factory\n- Old fact from 2020-01-01\n- Another 2020-02-02\n",
        )
        assert cmd_doctor(Namespace(probe=False), config) == 0
        out = capsys.readouterr().out
        assert "Stale entries: 2 unchanged in 90+ days (run: memsync stale)" in out
        assert "All checks passed." in out

    def test_failure_to_compute_still_passes(self, memory_file, monkeypatch, capsys):
        config, _ = self._prepare(memory_file, monkeypatch)

        def boom(*_a, **_k):
            raise OSError("disk gone")

        monkeypatch.setattr(stale, "find_stale", boom)
        assert cmd_doctor(Namespace(probe=False), config) == 0
        out = capsys.readouterr().out
        assert "Stale entries: could not be computed" in out
        assert "All checks passed." in out

    def test_stale_line_does_not_mask_real_failures(self, tmp_config, monkeypatch, capsys):
        config, _ = tmp_config
        monkeypatch.setattr(
            "memsync.cli._check_backend_readiness",
            lambda backend, _config: (backend == "claude_code", f"{backend} ready"),
        )
        # No GLOBAL_MEMORY.md: doctor still fails, and the stale line still prints.
        assert cmd_doctor(Namespace(probe=False), config) == 1
        assert "Stale entries: could not be computed" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def test_truncate():
    assert stale.truncate("x" * 120) == "x" * 120
    cut = stale.truncate("y" * 200)
    assert len(cut) == 120 and cut.endswith("...")
