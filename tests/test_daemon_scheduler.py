"""
Tests for memsync.daemon.scheduler

All jobs are tested in isolation by calling them directly with mocked filesystem
and mocked API. No real APScheduler scheduling occurs in these tests.
"""
from __future__ import annotations

import subprocess
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from memsync.config import Config, DaemonConfig
from memsync.runlog import run_record_only_ahead
from memsync.daemon.scheduler import (
    _daemon_llm_config,
    build_scheduler,
    job_backup_mirror,
    job_drift_check,
    job_nightly_harvest,
    job_nightly_refresh,
    job_weekly_digest,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def daemon_config(tmp_path: Path) -> Config:
    """Config with daemon enabled, sync_root pointing to tmp_path."""
    sync_root = tmp_path / "sync"
    memory_root = sync_root / ".claude-memory"
    (memory_root / "sessions").mkdir(parents=True)
    (memory_root / "backups").mkdir(parents=True)
    (memory_root / "GLOBAL_MEMORY.md").write_text(
        "# Global Memory\n\n## Identity\n- Test user\n\n## Hard constraints\n- Always test\n",
        encoding="utf-8",
    )
    claude_md = tmp_path / "claude" / "CLAUDE.md"
    claude_md.parent.mkdir(parents=True)
    claude_md.write_text("# Global Memory\n", encoding="utf-8")

    return Config(
        provider="custom",
        sync_root=sync_root,
        claude_md_target=claude_md,
        codex_agents_target=tmp_path / "AGENTS.md",
        daemon=DaemonConfig(
            enabled=True,
            refresh_enabled=True,
            backup_mirror_path="",
            drift_check_enabled=True,
            digest_enabled=False,
        ),
    )


# ---------------------------------------------------------------------------
# build_scheduler
# ---------------------------------------------------------------------------

class TestBuildScheduler:
    def test_returns_background_scheduler_by_default(self, daemon_config: Config) -> None:
        from apscheduler.schedulers.background import BackgroundScheduler

        scheduler = build_scheduler(daemon_config, blocking=False)
        assert isinstance(scheduler, BackgroundScheduler)

    def test_returns_blocking_scheduler_when_requested(self, daemon_config: Config) -> None:
        from apscheduler.schedulers.blocking import BlockingScheduler

        scheduler = build_scheduler(daemon_config, blocking=True)
        assert isinstance(scheduler, BlockingScheduler)

    def test_refresh_job_added_when_enabled(self, daemon_config: Config) -> None:
        scheduler = build_scheduler(daemon_config)
        job_ids = [j.id for j in scheduler.get_jobs()]
        assert any(jid.startswith("refresh_") for jid in job_ids)

    def test_refresh_job_not_added_when_disabled(self, daemon_config: Config) -> None:
        import dataclasses

        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(daemon_config.daemon, refresh_enabled=False),
        )
        scheduler = build_scheduler(cfg)
        job_ids = [j.id for j in scheduler.get_jobs()]
        assert not any(jid.startswith("refresh_") for jid in job_ids)

    def test_backup_mirror_job_added_when_path_set(
        self, daemon_config: Config, tmp_path: Path
    ) -> None:
        import dataclasses

        mirror = tmp_path / "mirror"
        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(daemon_config.daemon, backup_mirror_path=str(mirror)),
        )
        scheduler = build_scheduler(cfg)
        job_ids = [j.id for j in scheduler.get_jobs()]
        assert "backup_mirror" in job_ids

    def test_backup_mirror_job_not_added_when_path_empty(self, daemon_config: Config) -> None:
        scheduler = build_scheduler(daemon_config)
        job_ids = [j.id for j in scheduler.get_jobs()]
        assert "backup_mirror" not in job_ids

    def test_drift_check_job_added_when_enabled(self, daemon_config: Config) -> None:
        scheduler = build_scheduler(daemon_config)
        job_ids = [j.id for j in scheduler.get_jobs()]
        assert "drift_check" in job_ids

    def test_digest_job_not_added_when_disabled(self, daemon_config: Config) -> None:
        scheduler = build_scheduler(daemon_config)
        job_ids = [j.id for j in scheduler.get_jobs()]
        assert "weekly_digest" not in job_ids

    def test_digest_job_added_when_enabled(self, daemon_config: Config) -> None:
        import dataclasses

        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(daemon_config.daemon, digest_enabled=True),
        )
        scheduler = build_scheduler(cfg)
        job_ids = [j.id for j in scheduler.get_jobs()]
        assert "weekly_digest" in job_ids


class TestDaemonLlmConfig:
    def test_removes_ollama_by_default(self, daemon_config: Config) -> None:
        cfg = _daemon_llm_config(daemon_config)
        assert cfg.llm_backends == ["claude_code", "gemini_cli"]
        assert cfg.fallback_backend == "gemini_cli"

    def test_keeps_ollama_when_explicitly_allowed(self, daemon_config: Config) -> None:
        import dataclasses

        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(daemon_config.daemon, harvest_allow_ollama=True),
        )
        assert _daemon_llm_config(cfg).llm_backends == cfg.llm_backends


# ---------------------------------------------------------------------------
# job_nightly_refresh
# ---------------------------------------------------------------------------

class TestJobNightlyRefresh:
    def _write_notes(self, daemon_config: Config) -> Path:
        memory_root = daemon_config.sync_root / ".claude-memory"
        today = date.today().strftime("%Y-%m-%d")
        log = memory_root / "sessions" / f"{today}.md"
        log.write_text("Notes worth merging.", encoding="utf-8")
        return memory_root

    def test_defers_when_another_run_holds_the_store_lock(self, daemon_config: Config) -> None:
        """Only the harvest used to take the lock, so this job would read the
        memory, spend a minute in the LLM while a harvest on another machine
        wrote, then save a result computed from the pre-harvest file."""
        import json
        from datetime import UTC, datetime

        memory_root = self._write_notes(daemon_config)
        (memory_root / ".harvest.lock").write_text(
            json.dumps({
                "host": "other-machine",
                "pid": 4242,
                "ts": datetime.now(UTC).isoformat(),
            }),
            encoding="utf-8",
        )
        memory_path = memory_root / "GLOBAL_MEMORY.md"
        before = memory_path.read_text(encoding="utf-8")

        with patch("memsync.sync.refresh_memory_content") as mock_refresh:
            job_nightly_refresh(daemon_config)

        mock_refresh.assert_not_called()
        assert memory_path.read_text(encoding="utf-8") == before
        # The foreign lock must survive: stealing it would defeat the point.
        assert json.loads(
            (memory_root / ".harvest.lock").read_text(encoding="utf-8")
        )["host"] == "other-machine"

    def test_releases_the_lock_after_a_normal_run(self, daemon_config: Config) -> None:
        memory_root = self._write_notes(daemon_config)
        result = {"changed": False, "updated_content": "# Global Memory\n", "truncated": False}

        with patch("memsync.sync.refresh_memory_content", return_value=result):
            job_nightly_refresh(daemon_config)

        assert not (memory_root / ".harvest.lock").exists(), "lock left behind"

    def test_skips_when_no_session_log(self, daemon_config: Config) -> None:
        """No session log for today → early return, no API call."""
        with patch("memsync.sync.refresh_memory_content") as mock_refresh:
            job_nightly_refresh(daemon_config)
            mock_refresh.assert_not_called()

    def test_skips_when_session_log_empty(self, daemon_config: Config) -> None:
        memory_root = daemon_config.sync_root / ".claude-memory"
        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text("   \n", encoding="utf-8")

        with patch("memsync.sync.refresh_memory_content") as mock_refresh:
            job_nightly_refresh(daemon_config)
            mock_refresh.assert_not_called()

    def test_calls_api_when_notes_exist(self, daemon_config: Config) -> None:
        memory_root = daemon_config.sync_root / ".claude-memory"
        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text(
            "Today I worked on testing.", encoding="utf-8"
        )

        mock_result = {"changed": False, "updated_content": "# Global Memory\n", "truncated": False}

        with patch("memsync.sync.refresh_memory_content", return_value=mock_result) as mock_refresh:
            job_nightly_refresh(daemon_config)
            mock_refresh.assert_called_once()

    def test_writes_updated_memory_when_changed(self, daemon_config: Config) -> None:
        memory_root = daemon_config.sync_root / ".claude-memory"
        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text(
            "Worked on something new.", encoding="utf-8"
        )

        new_content = "# Global Memory\n\n## Identity\n- Updated user\n"
        mock_result = {"changed": True, "updated_content": new_content, "truncated": False}

        with patch("memsync.sync.refresh_memory_content", return_value=mock_result):
            with patch("memsync.claude_md.sync"):
                job_nightly_refresh(daemon_config)

        written = (memory_root / "GLOBAL_MEMORY.md").read_text(encoding="utf-8")
        assert written == new_content

    def test_does_not_raise_on_exception(self, daemon_config: Config) -> None:
        """Job must never propagate exceptions — daemon would crash."""
        memory_root = daemon_config.sync_root / ".claude-memory"
        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text("notes", encoding="utf-8")

        with patch(
            "memsync.sync.refresh_memory_content",
            side_effect=RuntimeError("boom"),
        ):
            job_nightly_refresh(daemon_config)  # must not raise

    def test_skips_when_sync_root_missing(self, tmp_path: Path) -> None:
        """No sync root → early return, no crash."""
        config = Config(provider="custom", sync_root=None)
        job_nightly_refresh(config)  # must not raise


# ---------------------------------------------------------------------------
# job_nightly_harvest
# ---------------------------------------------------------------------------

class TestJobNightlyHarvest:
    @staticmethod
    def _write_session(path: Path, text: str) -> None:
        path.write_text(
            '{"type":"user","message":{"role":"user","content":"' + text + '"}}\n',
            encoding="utf-8",
        )

    def test_picks_up_codex_rollouts_when_enabled(
        self, daemon_config: Config, tmp_path: Path
    ) -> None:
        import dataclasses
        import json

        codex = tmp_path / "codex" / "2026" / "01" / "01"
        codex.mkdir(parents=True)
        rollout = codex / "rollout-2026-01-01T00-00-00-widget.jsonl"
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"source": "vscode"}}) + "\n"
            + json.dumps({"type": "response_item", "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "Widget question."}]}}) + "\n",
            encoding="utf-8",
        )

        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(
                daemon_config.daemon,
                harvest_projects_dir=str(tmp_path / "no-claude-here"),
                harvest_codex=True,
                harvest_codex_sessions_dir=str(tmp_path / "codex"),
            ),
        )
        mock_result = {
            "changed": False,
            "changed_cold": False,
            "updated_content": "# Global Memory\n",
            "truncated": False,
            "malformed": False,
            "harvested_ids": [],
        }

        with patch(
            "memsync.sync.harvest_sessions_batched", return_value=mock_result
        ) as mock_harvest:
            job_nightly_harvest(cfg)

        assert mock_harvest.call_count == 1
        assert mock_harvest.call_args[0][0] == [(rollout.stem, "[USER]\nWidget question.")]

    def test_limits_sessions_per_run(self, daemon_config: Config, tmp_path: Path) -> None:
        import dataclasses

        projects = tmp_path / "projects"
        project = projects / "proj"
        project.mkdir(parents=True)
        for i in range(3):
            self._write_session(project / f"session-{i}.jsonl", f"note {i}")

        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(
                daemon_config.daemon,
                harvest_projects_dir=str(projects),
                harvest_max_sessions_per_run=2,
            ),
        )
        mock_result = {
            "changed": False,
            "changed_cold": False,
            "updated_content": "# Global Memory\n",
            "truncated": False,
            "malformed": False,
            "harvested_ids": [],
        }

        with patch(
            "memsync.sync.harvest_sessions_batched", return_value=mock_result
        ) as mock_harvest:
            job_nightly_harvest(cfg)

        # One batched merge for the whole run; sessions are capped at 2.
        assert mock_harvest.call_count == 1
        sessions_arg = mock_harvest.call_args[0][0]
        assert len(sessions_arg) == 2

    def test_runtime_budget_passed_as_deadline(
        self, daemon_config: Config, tmp_path: Path
    ) -> None:
        import dataclasses

        projects = tmp_path / "projects"
        project = projects / "proj"
        project.mkdir(parents=True)
        self._write_session(project / "a.jsonl", "a")
        self._write_session(project / "b.jsonl", "b")

        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(
                daemon_config.daemon,
                harvest_projects_dir=str(projects),
                harvest_max_runtime_seconds=10,
            ),
        )
        mock_result = {
            "changed": False,
            "changed_cold": False,
            "updated_content": "# Global Memory\n",
            "truncated": False,
            "malformed": False,
            "harvested_ids": [],
        }

        with patch(
            "memsync.sync.harvest_sessions_batched", return_value=mock_result
        ) as mock_harvest:
            job_nightly_harvest(cfg)

        # A configured runtime budget is handed to the batched harvest as a deadline.
        assert mock_harvest.call_count == 1
        assert mock_harvest.call_args.kwargs.get("deadline") is not None


# ---------------------------------------------------------------------------
# Scheduled writes reaching the store
# ---------------------------------------------------------------------------

def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):  # pragma: no cover
        return False
    return True


needs_git = pytest.mark.skipif(not _git_available(), reason="git not installed")


def _run_git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    )


@pytest.fixture
def daemon_config_with_store(daemon_config: Config, tmp_path: Path):
    """A daemon config whose memory root is a git store sharing an origin."""
    import dataclasses

    from memsync import store

    memory_root = daemon_config.sync_root / ".claude-memory"
    store.init_repo(memory_root)
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True, text=True
    )
    branch = store.status(memory_root).branch
    _run_git(memory_root, "remote", "add", "origin", str(bare))
    _run_git(memory_root, "push", "-u", "origin", branch)

    cfg = dataclasses.replace(daemon_config, git_enabled=True, git_autosync=True)
    return cfg, memory_root, bare


@needs_git
class TestScheduledWritesReachTheStore:
    """
    The CLI commits from its dispatcher, which no scheduled job goes through.
    Unattended refreshes and harvests therefore wrote memory and left it
    uncommitted and unpushed — indistinguishable, from any other machine, from
    a machine that had stopped harvesting.
    """

    @staticmethod
    def _harvest_result(new_content: str, ids: list[str]) -> dict:
        return {
            "changed": True,
            "changed_cold": False,
            "updated_content": new_content,
            "truncated": False,
            "malformed": False,
            "harvested_ids": ids,
        }

    def test_a_scheduled_harvest_commits_and_pushes(
        self, daemon_config_with_store, tmp_path: Path
    ) -> None:
        import dataclasses

        from memsync import store

        cfg, memory_root, _ = daemon_config_with_store
        projects = tmp_path / "projects"
        (projects / "proj").mkdir(parents=True)
        (projects / "proj" / "session-a.jsonl").write_text(
            '{"type":"user","message":{"role":"user","content":"a note"}}\n', encoding="utf-8"
        )
        cfg = dataclasses.replace(
            cfg, daemon=dataclasses.replace(cfg.daemon, harvest_projects_dir=str(projects))
        )

        with patch(
            "memsync.sync.harvest_sessions_batched",
            return_value=self._harvest_result("# Global Memory\n\n- harvested\n", ["session-a"]),
        ):
            job_nightly_harvest(cfg)

        st = store.status(memory_root)
        # The memory commit was pushed by the job's own sync; only the healthy
        # run record is left to ride along with the next one.
        assert (st.dirty, st.ahead, st.behind) == (False, 1, 0)
        assert run_record_only_ahead(memory_root) == 1
        log = subprocess.run(
            ["git", "-C", str(memory_root), "log", "-2", "--format=%s"],
            capture_output=True, text=True, check=True,
        ).stdout
        assert "nightly_harvest" in log

    def test_a_scheduled_refresh_commits_and_pushes(self, daemon_config_with_store) -> None:
        from memsync import store

        cfg, memory_root, _ = daemon_config_with_store
        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text("notes", encoding="utf-8")

        result = {
            "changed": True,
            "updated_content": "# Global Memory\n\n- refreshed\n",
            "truncated": False,
        }
        with patch("memsync.sync.refresh_memory_content", return_value=result):
            with patch("memsync.claude_md.sync"):
                job_nightly_refresh(cfg)

        st = store.status(memory_root)
        assert (st.dirty, st.ahead, st.behind) == (False, 1, 0)
        assert run_record_only_ahead(memory_root) == 1

    def test_a_scheduled_refresh_pulls_on_a_night_it_changed_nothing(
        self, daemon_config_with_store, tmp_path: Path
    ) -> None:
        # A no-op night is still the right moment to collect what the other
        # machines wrote; gating the sync on "did this run change anything"
        # would leave the store behind until the next night that did.
        cfg, memory_root, bare = daemon_config_with_store
        clone = tmp_path / "other"
        subprocess.run(
            ["git", "clone", str(bare), str(clone)], check=True, capture_output=True, text=True
        )
        (clone / "from-other.md").write_text("remote work\n", encoding="utf-8")
        _run_git(clone, "add", "-A")
        _run_git(
            clone, "-c", "user.email=other@localhost", "-c", "user.name=other",
            "commit", "-m", "the other machine wrote this",
        )
        _run_git(clone, "push", "origin", "HEAD")

        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text("notes", encoding="utf-8")
        result = {"changed": False, "updated_content": "# Global Memory\n", "truncated": False}
        with patch("memsync.sync.refresh_memory_content", return_value=result):
            job_nightly_refresh(cfg)

        assert (memory_root / "from-other.md").exists()

    def test_a_store_that_cannot_sync_does_not_fail_the_job(
        self, daemon_config_with_store
    ) -> None:
        # The memory write has already succeeded by then. Git failing is a
        # bookkeeping problem, not a reason to report a failed harvest.
        cfg, memory_root, _ = daemon_config_with_store
        _run_git(memory_root, "remote", "set-url", "origin", str(memory_root / "nope.git"))
        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text("notes", encoding="utf-8")

        new_content = "# Global Memory\n\n- refreshed\n"
        result = {"changed": True, "updated_content": new_content, "truncated": False}
        with patch("memsync.sync.refresh_memory_content", return_value=result):
            with patch("memsync.claude_md.sync"):
                job_nightly_refresh(cfg)  # must not raise

        assert (memory_root / "GLOBAL_MEMORY.md").read_text(encoding="utf-8") == new_content


def _other_machine_pushes(bare: Path, tmp_path: Path, line: str) -> None:
    """A second machine commits to the shared store while this one is idle."""
    other = tmp_path / "other-machine"
    subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
    memory = other / "GLOBAL_MEMORY.md"
    memory.write_text(memory.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")
    ident = ["-c", "user.email=t@example.com", "-c", "user.name=t"]
    subprocess.run(["git", "-C", str(other), *ident, "commit", "-qam", "other machine"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(other), "push", "-q"], check=True, capture_output=True)


@needs_git
class TestPullBeforeScheduledWrites:
    """
    Reconciling after the write is too late: the write itself is computed from
    a stale base. On 2026-10-23 a nightly harvest on pi-gateway ran on memory
    missing four commits pushed from the PC, its rebase conflicted, and the
    push was refused, so the harvest never left the Pi.
    """

    def test_refresh_reads_what_the_other_machine_pushed(
        self, daemon_config_with_store, tmp_path
    ) -> None:
        cfg, memory_root, bare = daemon_config_with_store
        _other_machine_pushes(bare, tmp_path, "- Widget Factory ships on Fridays")
        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text("notes", encoding="utf-8")

        seen: list[str] = []

        def fake_refresh(notes, current_memory, llm_config, current_cold):
            seen.append(current_memory)
            return {"changed": True, "truncated": False,
                    "updated_content": current_memory + "- refreshed\n"}

        with patch("memsync.sync.refresh_memory_content", side_effect=fake_refresh):
            with patch("memsync.claude_md.sync"):
                job_nightly_refresh(cfg)

        from memsync import store

        assert seen and "Widget Factory ships on Fridays" in seen[0]
        st = store.status(memory_root)
        assert (st.ahead, st.behind) == (1, 0), "only the run record should be left to push"
        assert run_record_only_ahead(memory_root) == 1

    def test_refresh_skips_rather_than_write_on_a_diverged_store(
        self, daemon_config_with_store, tmp_path
    ) -> None:
        cfg, memory_root, bare = daemon_config_with_store
        _other_machine_pushes(bare, tmp_path, "- remote version")
        memory_path = memory_root / "GLOBAL_MEMORY.md"
        memory_path.write_text(
            memory_path.read_text(encoding="utf-8") + "- local version\n", encoding="utf-8"
        )
        _run_git(memory_root, "-c", "user.email=t@example.com", "-c", "user.name=t",
                 "commit", "-qam", "unpushed local change")
        before = memory_path.read_text(encoding="utf-8")
        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text("notes", encoding="utf-8")

        with patch("memsync.sync.refresh_memory_content") as mock_refresh:
            job_nightly_refresh(cfg)

        mock_refresh.assert_not_called()
        assert memory_path.read_text(encoding="utf-8") == before

    def test_cli_store_lock_skips_the_action_on_a_diverged_store(
        self, daemon_config_with_store, tmp_path
    ) -> None:
        from memsync.cli import _with_store_lock

        cfg, memory_root, bare = daemon_config_with_store
        _other_machine_pushes(bare, tmp_path, "- remote version")
        memory_path = memory_root / "GLOBAL_MEMORY.md"
        memory_path.write_text(
            memory_path.read_text(encoding="utf-8") + "- local version\n", encoding="utf-8"
        )
        _run_git(memory_root, "-c", "user.email=t@example.com", "-c", "user.name=t",
                 "commit", "-qam", "unpushed local change")
        ran: list[bool] = []

        code = _with_store_lock(cfg, memory_root, lambda: ran.append(True) or 0,
                                label="harvest", quiet=True)

        assert code == 1
        assert not ran, "the write must not run on a store that failed to rebase"


# ---------------------------------------------------------------------------
# job_backup_mirror
# ---------------------------------------------------------------------------

class TestJobBackupMirror:
    def test_copies_files_to_mirror(self, daemon_config: Config, tmp_path: Path) -> None:
        import dataclasses

        mirror = tmp_path / "mirror"
        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(daemon_config.daemon, backup_mirror_path=str(mirror)),
        )
        job_backup_mirror(cfg)

        assert (mirror / "GLOBAL_MEMORY.md").exists()

    def test_creates_mirror_directory(self, daemon_config: Config, tmp_path: Path) -> None:
        import dataclasses

        mirror = tmp_path / "deep" / "mirror"
        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(daemon_config.daemon, backup_mirror_path=str(mirror)),
        )
        assert not mirror.exists()
        job_backup_mirror(cfg)
        assert mirror.exists()

    def test_does_not_raise_on_exception(self, daemon_config: Config) -> None:
        import dataclasses

        cfg = dataclasses.replace(
            daemon_config,
            daemon=dataclasses.replace(
                daemon_config.daemon, backup_mirror_path="/nonexistent/\x00bad"
            ),
        )
        # Should log the error, not raise
        job_backup_mirror(cfg)  # must not raise


# ---------------------------------------------------------------------------
# job_drift_check
# ---------------------------------------------------------------------------

class TestJobDriftCheck:
    def test_sends_notification_when_out_of_sync(self, daemon_config: Config) -> None:
        with patch("memsync.claude_md.target_is_synced", return_value=False):
            with patch("memsync.daemon.notify.notify") as mock_notify:
                job_drift_check(daemon_config)
                mock_notify.assert_called_once()
                call_kwargs = mock_notify.call_args
                assert "out of sync" in call_kwargs[1]["subject"].lower()

    def test_no_notification_when_in_sync(self, daemon_config: Config) -> None:
        with patch("memsync.claude_md.target_is_synced", return_value=True):
            with patch("memsync.daemon.notify.notify") as mock_notify:
                job_drift_check(daemon_config)
                mock_notify.assert_not_called()

    def test_skips_when_memory_missing(self, daemon_config: Config) -> None:
        memory_path = daemon_config.sync_root / ".claude-memory" / "GLOBAL_MEMORY.md"
        memory_path.unlink()

        with patch("memsync.daemon.notify.notify") as mock_notify:
            job_drift_check(daemon_config)
            mock_notify.assert_not_called()

    def test_does_not_raise_on_exception(self, daemon_config: Config) -> None:
        with patch("memsync.claude_md.target_is_synced", side_effect=RuntimeError("boom")):
            job_drift_check(daemon_config)  # must not raise

    def test_projection_compares_against_the_core_not_the_source(
        self, daemon_config: Config, tmp_path: Path
    ) -> None:
        """With projection on, the targets are meant to point at the generated
        core. Comparing them to GLOBAL_MEMORY.md reported drift on every run,
        so the alert fired every interval on a correctly-synced machine."""
        import dataclasses

        cfg = dataclasses.replace(daemon_config, projection_enabled=True)
        core = tmp_path / "CLAUDE_CORE.md"
        core.write_text("# projected core", encoding="utf-8")

        seen: list = []

        def fake_is_synced(source, label, target):
            seen.append(source)
            return True

        with patch("memsync.projection.core_path", return_value=core):
            with patch("memsync.claude_md.target_is_synced", side_effect=fake_is_synced):
                with patch("memsync.daemon.notify.notify") as mock_notify:
                    job_drift_check(cfg)

        mock_notify.assert_not_called()
        assert seen, "drift check compared nothing"
        assert all(s == core for s in seen), (
            f"expected comparison against the core, got {set(seen)}"
        )

    def test_projection_skips_when_core_not_built_yet(
        self, daemon_config: Config, tmp_path: Path
    ) -> None:
        import dataclasses

        cfg = dataclasses.replace(daemon_config, projection_enabled=True)
        missing_core = tmp_path / "not-built" / "CLAUDE_CORE.md"

        with patch("memsync.projection.core_path", return_value=missing_core):
            with patch("memsync.daemon.notify.notify") as mock_notify:
                job_drift_check(cfg)
                mock_notify.assert_not_called()


# ---------------------------------------------------------------------------
# Scheduled writes sync the projected core, not the raw memory
# ---------------------------------------------------------------------------

_PROJECTED_MEMORY = (
    "# Global Memory\n\n"
    "## Hard constraints\n- Always test\n\n"
    "## Widget Factory\n- Sprocket line runs on Tuesdays\n"
)


@pytest.fixture
def projected_config(daemon_config: Config, tmp_path: Path) -> Config:
    import dataclasses

    return dataclasses.replace(
        daemon_config,
        projection_enabled=True,
        projection_root=tmp_path / "local",
        skill_root=tmp_path / "skills" / "memsync-memory",
    )


def _assert_targets_hold_the_core(config: Config) -> None:
    from memsync.claude_md import BLOCK_BEGIN, BLOCK_END
    from memsync.projection import core_path

    core = core_path(config).read_text(encoding="utf-8")
    assert "Sprocket line" not in core, "project detail leaked into the core"
    assert "Always test" in core

    assert config.claude_md_target.read_text(encoding="utf-8") == core

    agents = config.codex_agents_target.read_text(encoding="utf-8")
    begin = agents.index(BLOCK_BEGIN) + len(BLOCK_BEGIN)
    assert agents[begin:agents.index(BLOCK_END)].strip() == core.strip()
    assert "Sprocket line" not in agents


def _write_today_notes(config: Config) -> Path:
    memory_root = config.sync_root / ".claude-memory"
    today = date.today().strftime("%Y-%m-%d")
    (memory_root / "sessions" / f"{today}.md").write_text(
        "Worked on the sprocket line.", encoding="utf-8"
    )
    return memory_root


class TestScheduledWritesSyncTheCore:
    """The nightly jobs used to sync GLOBAL_MEMORY.md straight into CLAUDE.md,
    so with projection on every refresh put the full memory back into resident
    context and the drift check, which compares against the core, flagged it."""

    def test_nightly_refresh_syncs_the_core(self, projected_config: Config) -> None:
        memory_root = _write_today_notes(projected_config)
        result = {"changed": True, "updated_content": _PROJECTED_MEMORY, "truncated": False}

        with patch("memsync.sync.refresh_memory_content", return_value=result):
            job_nightly_refresh(projected_config)

        memory = (memory_root / "GLOBAL_MEMORY.md").read_text(encoding="utf-8")
        assert memory == _PROJECTED_MEMORY
        _assert_targets_hold_the_core(projected_config)

    def test_nightly_harvest_syncs_the_core(
        self, projected_config: Config, tmp_path: Path
    ) -> None:
        import dataclasses

        project = tmp_path / "projects" / "proj"
        project.mkdir(parents=True)
        (project / "session-1.jsonl").write_text(
            '{"type":"user","message":{"role":"user","content":"sprockets"}}\n',
            encoding="utf-8",
        )
        cfg = dataclasses.replace(
            projected_config,
            daemon=dataclasses.replace(
                projected_config.daemon, harvest_projects_dir=str(tmp_path / "projects")
            ),
        )
        result = {
            "changed": True,
            "changed_cold": False,
            "updated_content": _PROJECTED_MEMORY,
            "truncated": False,
            "malformed": False,
            "harvested_ids": ["session-1"],
        }

        with patch("memsync.sync.harvest_sessions_batched", return_value=result):
            job_nightly_harvest(cfg)

        memory_root = cfg.sync_root / ".claude-memory"
        memory = (memory_root / "GLOBAL_MEMORY.md").read_text(encoding="utf-8")
        assert memory == _PROJECTED_MEMORY
        _assert_targets_hold_the_core(cfg)

    def test_drift_check_is_quiet_after_a_refresh(self, projected_config: Config) -> None:
        from memsync.projection import sync_resident

        memory_root = _write_today_notes(projected_config)
        # A machine already set up for projection has a core on disk; without
        # one the drift check skips and this test could not fail.
        sync_resident(memory_root / "GLOBAL_MEMORY.md", projected_config)
        result = {"changed": True, "updated_content": _PROJECTED_MEMORY, "truncated": False}

        with patch("memsync.sync.refresh_memory_content", return_value=result):
            job_nightly_refresh(projected_config)
        with patch("memsync.daemon.notify.notify") as mock_notify:
            job_drift_check(projected_config)

        mock_notify.assert_not_called()

    def test_projection_off_still_syncs_the_raw_memory(self, daemon_config: Config) -> None:
        _write_today_notes(daemon_config)
        result = {"changed": True, "updated_content": _PROJECTED_MEMORY, "truncated": False}

        with patch("memsync.sync.refresh_memory_content", return_value=result):
            job_nightly_refresh(daemon_config)

        claude_md = daemon_config.claude_md_target.read_text(encoding="utf-8")
        assert claude_md == _PROJECTED_MEMORY


# ---------------------------------------------------------------------------
# job_weekly_digest
# ---------------------------------------------------------------------------

class TestJobWeeklyDigest:
    def test_calls_generate_and_send(self, daemon_config: Config) -> None:
        with patch("memsync.daemon.digest.generate_and_send") as mock_send:
            import dataclasses

            cfg = dataclasses.replace(
                daemon_config,
                daemon=dataclasses.replace(daemon_config.daemon, digest_enabled=True),
            )
            job_weekly_digest(cfg)
            mock_send.assert_called_once_with(cfg)

    def test_does_not_raise_on_exception(self, daemon_config: Config) -> None:
        with patch(
            "memsync.daemon.digest.generate_and_send",
            side_effect=RuntimeError("smtp error"),
        ):
            job_weekly_digest(daemon_config)  # must not raise
