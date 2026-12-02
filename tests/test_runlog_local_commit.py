"""
Run records commit locally on healthy runs and push only on failure.

These use real throwaway git repos (a bare origin plus a clone) with synthetic
"Widget Factory" content. No LLM backend is ever launched.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess

import pytest

from memsync import store
from memsync.cli import _print_store_divergence, cmd_doctor
from memsync.config import Config
from memsync.runlog import RunRecord, commit_hook, run_record_only_ahead

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def remote_store(tmp_path, monkeypatch):
    monkeypatch.setattr("memsync.usage.socket.gethostname", lambda: "widget-host")
    root = tmp_path / "sync" / ".claude-memory"
    root.mkdir(parents=True)
    (root / "GLOBAL_MEMORY.md").write_text(
        "# Global Memory\n\n## Hard constraints\n- Widget Factory rule\n", encoding="utf-8"
    )
    (root / "MEMORY_ARCHIVE.md").write_text("# Archive\n", encoding="utf-8")
    config = Config(
        sync_root=tmp_path / "sync",
        provider="custom",
        git_enabled=True,
        git_autosync=True,
        projection_root=tmp_path / "local",
        skill_root=tmp_path / "skills" / "memsync-memory",
        claude_md_target=tmp_path / "targets" / "CLAUDE.md",
        codex_agents_target=tmp_path / "targets" / "AGENTS.md",
    )
    store.init_repo(root)
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    branch = store.status(root).branch
    _git(root, "remote", "add", "origin", str(bare))
    _git(root, "push", "-u", "origin", branch)
    return config, root, bare, branch


def _finish_run(root, *, fail: bool):
    run = RunRecord("harvest", "scheduler", memory_root=root)
    commit_hook(run, "harvest", git_enabled=True, remote=True)
    if fail:
        run.fail(RuntimeError("widget backend down"))
    run.finish()


def _doctor_store_line(config, capsys):
    capsys.readouterr()
    cmd_doctor(argparse.Namespace(probe=False), config)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "Store in sync" in ln]
    assert lines, "doctor should report on store sync"
    return lines[0]


class TestHookPushBehavior:
    def test_healthy_run_commits_locally_and_does_not_push(self, remote_store):
        _, root, _, _ = remote_store
        _finish_run(root, fail=False)
        st = store.status(root)
        assert (st.ahead, st.behind, st.dirty) == (1, 0, False)
        assert _git(root, "log", "-1", "--format=%s") == "memsync: harvest run record"
        assert run_record_only_ahead(root) == 1

    def test_failed_run_is_pushed_immediately(self, remote_store):
        _, root, _, _ = remote_store
        _finish_run(root, fail=False)  # an earlier healthy record, still local
        _finish_run(root, fail=True)
        st = store.status(root)
        assert (st.ahead, st.behind, st.dirty) == (0, 0, False)


class TestDoctorAndStatus:
    def test_doctor_passes_with_only_run_records_ahead(self, remote_store, capsys):
        config, root, _, _ = remote_store
        _finish_run(root, fail=False)
        _finish_run(root, fail=False)
        line = _doctor_store_line(config, capsys)
        assert "✗" not in line, line
        assert "2 run-record commit(s) to push with the next sync" in line

    def test_doctor_fails_when_a_real_commit_is_also_ahead(self, remote_store, capsys):
        config, root, _, _ = remote_store
        _finish_run(root, fail=False)
        (root / "GLOBAL_MEMORY.md").write_text(
            "# Global Memory\n\n## Hard constraints\n- Widget Factory rule\n- new fact\n",
            encoding="utf-8",
        )
        store.snapshot(root, "memsync: refresh")
        assert run_record_only_ahead(root) == 1
        assert store.status(root).ahead == 2
        line = _doctor_store_line(config, capsys)
        assert "✗" in line, line
        assert "not pushed" in line

    def test_commit_touching_other_files_is_not_run_record_only(self, remote_store):
        _, root, _, _ = remote_store
        (root / "usage.jsonl").write_text("{}\n", encoding="utf-8")
        (root / "notes.md").write_text("widget\n", encoding="utf-8")
        store.snapshot(root, "memsync: harvest run record")
        assert run_record_only_ahead(root) == 0

    def test_diverged_still_fails(self, remote_store, tmp_path, capsys):
        config, root, bare, branch = remote_store
        _finish_run(root, fail=False)
        other = tmp_path / "other"
        subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True)
        (other / "elsewhere.md").write_text("widget\n", encoding="utf-8")
        _git(other, "add", "-A")
        _git(other, "-c", "user.email=o@localhost", "-c", "user.name=o", "commit", "-m", "other")
        _git(other, "push", "origin", branch)
        _git(root, "fetch", "origin")
        line = _doctor_store_line(config, capsys)
        assert "✗" in line and "diverged" in line

    def test_status_line_says_pending_run_records(self, remote_store, capsys):
        _, root, _, _ = remote_store
        _finish_run(root, fail=False)
        capsys.readouterr()
        _print_store_divergence(root)
        out = capsys.readouterr().out
        assert "in sync with upstream" in out
        assert "(1 run-record commit(s) pending push)" in out
        assert "ahead" not in out

    def test_status_line_still_reports_real_ahead(self, remote_store, capsys):
        _, root, _, _ = remote_store
        (root / "GLOBAL_MEMORY.md").write_text("# Global Memory\n- changed\n", encoding="utf-8")
        store.snapshot(root, "memsync: refresh")
        capsys.readouterr()
        _print_store_divergence(root)
        assert "1 ahead, 0 behind" in capsys.readouterr().out

    def test_no_upstream_returns_zero(self, tmp_path):
        root = tmp_path / "solo"
        root.mkdir()
        (root / "GLOBAL_MEMORY.md").write_text("# Widget\n", encoding="utf-8")
        store.init_repo(root)
        assert run_record_only_ahead(root) == 0
        assert run_record_only_ahead(tmp_path / "missing") == 0
