"""
Resident context must follow GLOBAL_MEMORY.md even when a pull, not a local
write, is what changed it.

On 2026-12-02 a store merge was pulled onto two machines. Both kept the old
constraints in CLAUDE.md until `memsync project` ran by hand, and doctor said
"synced" on both, because it compared CLAUDE.md with a core that was just as
stale. These tests pin the three halves of the fix: pulls re-project, doctor
compares against a fresh projection, and the drift check heals.
"""

import dataclasses
import subprocess
from unittest.mock import patch

import pytest

from memsync import store
from memsync.cli import _snapshot_store, cmd_doctor, cmd_project, cmd_store
from memsync.config import Config
from memsync.projection import (
    core_path,
    refresh_resident_if_stale,
    resident_staleness,
    sync_resident,
    topics_path,
)

HOT = (
    "### Widget Factory\n- ships on Tuesdays\n\n"
    "## Hard constraints\n- Never publish without approval\n"
)
NEW_RULE = "- Backups before every write"


def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):  # pragma: no cover
        return False
    return True


needs_git = pytest.mark.skipif(not _git_available(), reason="git not installed")


def _args(**kwargs):
    class Namespace:
        pass

    ns = Namespace()
    for key, value in kwargs.items():
        setattr(ns, key, value)
    return ns


def _run_git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def projected(tmp_path):
    """A projection-enabled config whose output is current, all under tmp_path."""
    root = tmp_path / "sync" / ".claude-memory"
    root.mkdir(parents=True)
    memory = root / "GLOBAL_MEMORY.md"
    memory.write_text(HOT, encoding="utf-8")
    config = Config(
        sync_root=tmp_path / "sync",
        provider="custom",
        projection_enabled=True,
        projection_root=tmp_path / "local",
        skill_root=tmp_path / "skills" / "memsync-memory",
        claude_md_target=tmp_path / "targets" / "CLAUDE.md",
        codex_agents_target=tmp_path / "targets" / "AGENTS.md",
    )
    sync_resident(memory, config)
    return config, root, memory


def _add_rule(memory):
    memory.write_text(HOT + NEW_RULE + "\n", encoding="utf-8")


@pytest.mark.smoke
class TestResidentStaleness:
    def test_current_right_after_projecting(self, projected):
        config, _, memory = projected
        assert resident_staleness(memory, config) is None

    def test_constraint_change_makes_the_core_stale(self, projected):
        config, _, memory = projected
        _add_rule(memory)
        assert "core" in resident_staleness(memory, config)

    def test_project_section_change_is_caught_through_its_topic(self, projected):
        # A topic edit never touches the core, so comparing the core alone
        # would call this current.
        config, _, memory = projected
        memory.write_text(HOT.replace("Tuesdays", "Thursdays"), encoding="utf-8")
        assert "topic" in resident_staleness(memory, config)

    def test_new_section_is_caught(self, projected):
        config, _, memory = projected
        memory.write_text("### Gadget Works\n- new\n\n" + HOT, encoding="utf-8")
        assert resident_staleness(memory, config) is not None

    def test_hand_edited_target_is_caught(self, projected):
        # Replace the target rather than write into it: on Mac/Linux CLAUDE.md
        # is a symlink to the core, so writing through it edits the core
        # instead (caught too, but as a stale core; see the test above).
        config, _, memory = projected
        config.claude_md_target.unlink()
        config.claude_md_target.write_text("edited by hand\n", encoding="utf-8")
        assert "CLAUDE.md" in resident_staleness(memory, config)

    def test_writing_through_a_symlinked_target_is_caught(self, projected):
        config, _, memory = projected
        target = config.claude_md_target
        with open(target, "a", encoding="utf-8") as f:
            f.write("edited by hand\n")
        assert resident_staleness(memory, config) is not None

    def test_without_projection_compares_targets_to_the_source(self, tmp_path):
        memory = tmp_path / "GLOBAL_MEMORY.md"
        memory.write_text(HOT, encoding="utf-8")
        config = Config(
            claude_md_target=tmp_path / "CLAUDE.md",
            codex_agents_target=tmp_path / "AGENTS.md",
        )
        sync_resident(memory, config)
        assert resident_staleness(memory, config) is None
        _add_rule(memory)
        assert resident_staleness(memory, config) is not None


class TestRefreshResidentIfStale:
    def test_refreshes_and_reports_why(self, projected):
        config, _, memory = projected
        _add_rule(memory)
        assert refresh_resident_if_stale(memory, config)
        assert NEW_RULE in core_path(config).read_text(encoding="utf-8")
        assert NEW_RULE in config.claude_md_target.read_text(encoding="utf-8")
        assert resident_staleness(memory, config) is None

    def test_does_nothing_when_current(self, projected):
        config, _, memory = projected
        with patch("memsync.projection.sync_resident") as mock_sync:
            assert refresh_resident_if_stale(memory, config) is None
        mock_sync.assert_not_called()

    def test_never_raises(self, projected):
        # It runs after work that already succeeded; a failure here must not
        # turn a good harvest into a failed one.
        config, _, memory = projected
        _add_rule(memory)
        with patch("memsync.projection.sync_resident", side_effect=OSError("disk full")):
            assert refresh_resident_if_stale(memory, config) is None

    def test_stale_topic_files_are_pruned(self, projected):
        config, _, memory = projected
        memory.write_text("## Hard constraints\n- Only rule\n", encoding="utf-8")
        refresh_resident_if_stale(memory, config)
        assert list(topics_path(config).glob("*.md")) == []


@pytest.mark.smoke
class TestDoctorComparesWithTheSource:
    def test_flags_a_core_older_than_the_source(self, projected, capsys):
        # The exact 2026-12-02 state: CLAUDE.md matches the core, and both are
        # older than GLOBAL_MEMORY.md. "CLAUDE.md synced" alone passed.
        config, _, memory = projected
        _add_rule(memory)
        cmd_doctor(_args(probe=False), config)
        out = capsys.readouterr().out
        line = next(ln for ln in out.splitlines() if "Resident context current" in ln)
        assert "✗" in line and "memsync project" in line

    def test_passes_when_current(self, projected, capsys):
        config, _, _ = projected
        cmd_doctor(_args(probe=False), config)
        line = next(
            ln for ln in capsys.readouterr().out.splitlines()
            if "Resident context current" in ln
        )
        assert "✓" in line

    def test_project_clears_the_failure(self, projected, capsys):
        config, _, memory = projected
        _add_rule(memory)
        assert cmd_project(_args(dry_run=False, force=False), config) == 0
        capsys.readouterr()
        cmd_doctor(_args(probe=False), config)
        line = next(
            ln for ln in capsys.readouterr().out.splitlines()
            if "Resident context current" in ln
        )
        assert "✓" in line


@pytest.fixture
def projected_with_remote(projected, tmp_path):
    config, root, memory = projected
    config = dataclasses.replace(config, git_enabled=True, git_autosync=True)
    store.init_repo(root)
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    branch = store.status(root).branch
    _run_git(root, "remote", "add", "origin", str(bare))
    _run_git(root, "push", "-u", "origin", branch)
    return config, root, memory, bare, branch


def _other_machine_adds_rule(bare, tmp_path, branch):
    clone = tmp_path / "other-machine"
    subprocess.run(["git", "clone", str(bare), str(clone)], check=True, capture_output=True)
    (clone / "GLOBAL_MEMORY.md").write_text(HOT + NEW_RULE + "\n", encoding="utf-8")
    _run_git(clone, "add", "-A")
    _run_git(
        clone, "-c", "user.email=other@localhost", "-c", "user.name=other",
        "commit", "-m", "the other machine added a rule",
    )
    _run_git(clone, "push", "origin", branch)


@needs_git
class TestPullsReproject:
    def test_store_sync_reprojects_pulled_memory(self, projected_with_remote, tmp_path, capsys):
        config, _, _, bare, branch = projected_with_remote
        _other_machine_adds_rule(bare, tmp_path, branch)

        assert cmd_store(_args(store_command="sync"), config) == 0

        assert NEW_RULE in config.claude_md_target.read_text(encoding="utf-8")
        assert "resident context refreshed" in capsys.readouterr().out

    def test_autosync_reprojects_what_its_pull_brought_in(
        self, projected_with_remote, tmp_path
    ):
        # autosync pulls after the local write was projected, so remote memory
        # arriving in that pull had nothing to project it.
        config, root, _, bare, branch = projected_with_remote
        _other_machine_adds_rule(bare, tmp_path, branch)
        (root / "MEMORY_ARCHIVE.md").write_text("# Archive\n- local\n", encoding="utf-8")

        _snapshot_store(config, root, "memsync: harvest")

        assert NEW_RULE in config.claude_md_target.read_text(encoding="utf-8")

    def test_daemon_snapshot_reprojects_too(self, projected_with_remote, tmp_path):
        from memsync.daemon.scheduler import _snapshot_store as daemon_snapshot

        config, root, _, bare, branch = projected_with_remote
        _other_machine_adds_rule(bare, tmp_path, branch)
        (root / "MEMORY_ARCHIVE.md").write_text("# Archive\n- local\n", encoding="utf-8")

        daemon_snapshot(config, root, "nightly_harvest")

        assert NEW_RULE in config.claude_md_target.read_text(encoding="utf-8")

    def test_run_record_hook_reprojects_after_a_no_change_run(
        self, projected_with_remote, tmp_path
    ):
        # A harvest with nothing new writes no memory; the run-record commit is
        # then the only pull of the run, and nothing projected after it.
        from memsync.runlog import RunRecord, commit_hook

        config, root, _, bare, branch = projected_with_remote
        _other_machine_adds_rule(bare, tmp_path, branch)
        run = RunRecord("harvest", "auto", memory_root=root)
        commit_hook(run, "harvest", True, True, config=config)
        (root / "usage.jsonl").write_text('{"event": "harvest_run"}\n', encoding="utf-8")

        run.post_write("no_change")

        assert NEW_RULE in config.claude_md_target.read_text(encoding="utf-8")


class TestDriftCheckHeals:
    def test_heals_a_stale_projection_without_alerting(self, projected):
        from memsync.daemon.scheduler import job_drift_check

        config, _, memory = projected
        _add_rule(memory)
        with patch("memsync.daemon.notify.notify") as mock_notify:
            job_drift_check(config)
        mock_notify.assert_not_called()
        assert NEW_RULE in config.claude_md_target.read_text(encoding="utf-8")

    def test_still_alerts_when_healing_cannot_fix_it(self, projected):
        from memsync.daemon.scheduler import job_drift_check

        config, _, memory = projected
        _add_rule(memory)
        with patch("memsync.projection.sync_resident", side_effect=OSError("read-only")):
            with patch("memsync.daemon.notify.notify") as mock_notify:
                job_drift_check(config)
        # The target still matches the (stale) core, so only the source
        # comparison can notice. One alert, naming the staleness.
        assert NEW_RULE not in config.claude_md_target.read_text(encoding="utf-8")
        mock_notify.assert_called_once()
        assert "stale" in mock_notify.call_args[1]["body"]
