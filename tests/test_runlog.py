"""
Tests for run-outcome records (memsync.runlog) and where they are written and
shown: scheduled jobs, CLI harvest --all / refresh, `status` and `doctor`.

Fixtures are synthetic on purpose (machines "widget-host" and "gadget-laptop").
No test here may launch a real claude/codex/gemini/ollama process: the autouse
guard below makes any attempt to reach the LLM layer fail the test.
"""
from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from memsync import cli
from memsync.cli import cmd_doctor, cmd_harvest, cmd_status
from memsync.config import Config, DaemonConfig
from memsync.daemon.scheduler import job_nightly_harvest, job_nightly_refresh
from memsync.llm import LLMError
from memsync.runlog import (
    MAX_REASON_CHARS,
    MAX_REASONS,
    RunRecord,
    format_last_runs,
    latest_runs,
    reasons_from_exception,
    recent_runs_verdict,
    sanitize_reason,
)
from memsync.usage import load_usage

MULTI_BACKEND_ERROR = (
    "All LLM backends failed:\n"
    "claude_code: exited 1: not logged in\n"
    "gemini_cli: quota exceeded, retry later\n"
    "ollama: connection refused"
)


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    """A real backend launch fails the test instead of spending anything."""

    def _boom(*args, **kwargs):
        raise AssertionError("test attempted a real LLM call")

    monkeypatch.setattr("memsync.llm.call_llm", _boom)
    monkeypatch.setattr("memsync.llm.call_llm_with_backend", _boom)
    monkeypatch.setattr("memsync.sync.call_llm", _boom, raising=False)
    monkeypatch.setattr("memsync.cli._ACTIVE_RUN", None)


@pytest.fixture
def host(monkeypatch):
    monkeypatch.setattr("memsync.usage.socket.gethostname", lambda: "widget-host")


@pytest.fixture
def daemon_cfg(tmp_path: Path) -> tuple[Config, Path, Path]:
    sync_root = tmp_path / "sync"
    memory_root = sync_root / ".claude-memory"
    (memory_root / "sessions").mkdir(parents=True)
    (memory_root / "backups").mkdir(parents=True)
    (memory_root / "GLOBAL_MEMORY.md").write_text(
        "# Global Memory\n\n## Hard constraints\n- Always test\n", encoding="utf-8"
    )
    projects = tmp_path / "projects"
    (projects / "proj").mkdir(parents=True)
    (projects / "proj" / "session-a.jsonl").write_text(
        '{"type":"user","message":{"role":"user","content":"a widget note"}}\n',
        encoding="utf-8",
    )
    cfg = Config(
        provider="custom",
        sync_root=sync_root,
        claude_md_target=tmp_path / "claude" / "CLAUDE.md",
        codex_agents_target=tmp_path / "AGENTS.md",
        daemon=DaemonConfig(
            enabled=True, harvest_projects_dir=str(projects), backup_mirror_path="",
        ),
    )
    return cfg, memory_root, projects


def _runs(memory_root: Path, command: str = "harvest_run") -> list[dict]:
    return [e for e in load_usage(memory_root) if e.get("command") == command]


def _batched(**over) -> dict:
    base = {
        "changed": True, "changed_cold": False,
        "updated_content": "# Global Memory\n\n- widget fact\n",
        "truncated": False, "malformed": False, "harvested_ids": ["session-a"],
        "failed_ids": [],
    }
    base.update(over)
    return base


def _record(machine: str, command: str, outcome: str, age_h: float = 1.0, **extra) -> dict:
    ts = datetime.now(UTC) - timedelta(hours=age_h)
    return {
        "ts": ts.isoformat(), "machine": machine, "command": f"{command}_run",
        "outcome": outcome, "source": "scheduler", **extra,
    }


def _write_log(memory_root: Path, records: list[dict]) -> None:
    (memory_root / "usage.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# Scheduled jobs
# ---------------------------------------------------------------------------

class TestScheduledHarvestRecords:
    def test_success_writes_one_ok_record(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        with patch("memsync.sync.harvest_sessions_batched", return_value=_batched()):
            job_nightly_harvest(cfg)

        (rec,) = _runs(memory_root)
        assert rec["outcome"] == "ok"
        assert rec["machine"] == "widget-host"
        assert rec["source"] == "scheduler"
        assert rec["sessions"] == 1
        assert rec["updated"] == 1
        assert "duration_s" in rec
        assert "reasons" not in rec

    def test_no_change_is_recorded_too(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        with patch(
            "memsync.sync.harvest_sessions_batched",
            return_value=_batched(changed=False),
        ):
            job_nightly_harvest(cfg)
        (rec,) = _runs(memory_root)
        assert rec["outcome"] == "no_change"

    def test_backend_failure_records_one_reason_per_backend(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        with patch(
            "memsync.sync.harvest_sessions_batched",
            side_effect=LLMError(MULTI_BACKEND_ERROR),
        ):
            job_nightly_harvest(cfg)  # must not raise, as before

        (rec,) = _runs(memory_root)
        assert rec["outcome"] == "failed"
        assert rec["error_class"] == "LLMError"
        assert len(rec["reasons"]) == 3
        assert rec["reasons"][0].startswith("claude_code:")
        assert rec["reasons"][1].startswith("gemini_cli:")
        assert rec["reasons"][2].startswith("ollama:")

    def test_extract_failures_with_nothing_written_is_failed(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        result = _batched(
            changed=False, harvested_ids=[],
            failed_ids=[("session-a", "extract failed: All LLM backends failed:")],
            failure_errors=[MULTI_BACKEND_ERROR],
        )
        with patch("memsync.sync.harvest_sessions_batched", return_value=result):
            job_nightly_harvest(cfg)
        (rec,) = _runs(memory_root)
        assert rec["outcome"] == "failed"
        assert rec["errors"] == 1
        assert len(rec["reasons"]) == 3

    def test_sync_failure_after_successful_write_is_sync_failed(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        cfg = dataclasses.replace(cfg, git_enabled=True, git_autosync=True)
        report = [("error", "pull skipped — pull failed and the rebase was aborted")]
        with (
            patch("memsync.sync.harvest_sessions_batched", return_value=_batched()),
            patch("memsync.store.autosync", return_value=report),
            patch("memsync.store.snapshot", return_value=None),
            patch("memsync.runlog.store_ahead_behind", return_value=(41, 26)),
        ):
            job_nightly_harvest(cfg)

        (rec,) = _runs(memory_root)
        assert rec["outcome"] == "sync_failed"
        assert "rebase was aborted" in rec["reasons"][0]
        assert (rec["ahead"], rec["behind"]) == (41, 26)
        # The memory write itself went through.
        assert "widget fact" in (memory_root / "GLOBAL_MEMORY.md").read_text(encoding="utf-8")

    def test_pull_before_write_failure_is_recorded(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        cfg = dataclasses.replace(cfg, git_enabled=True, git_autosync=True)
        from memsync import store

        with (
            patch(
                "memsync.store.pull_before_write",
                side_effect=store.StoreError("pull failed and the rebase was aborted"),
            ),
            patch("memsync.store.snapshot", return_value=None),
        ):
            job_nightly_harvest(cfg)
        (rec,) = _runs(memory_root)
        assert rec["outcome"] == "failed"
        assert rec["error_class"] == "StoreError"

    def test_refresh_job_records_success_and_failure(self, daemon_cfg, host):
        from datetime import date

        cfg, memory_root, _ = daemon_cfg
        today = date.today().strftime("%Y-%m-%d")
        (memory_root / "sessions" / f"{today}.md").write_text("notes\n", encoding="utf-8")

        result = {
            "changed": True, "changed_cold": False,
            "updated_content": "# Global Memory\n\n- refreshed\n",
        }
        with patch("memsync.sync.refresh_memory_content", return_value=result):
            job_nightly_refresh(cfg)
        with patch(
            "memsync.sync.refresh_memory_content", side_effect=LLMError(MULTI_BACKEND_ERROR)
        ):
            job_nightly_refresh(cfg)

        first, second = _runs(memory_root, "refresh_run")
        assert first["outcome"] == "ok"
        assert second["outcome"] == "failed"
        assert len(second["reasons"]) == 3


class TestTelemetryNeverBreaksTheWork:
    def test_recording_failure_does_not_change_a_successful_job(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        with (
            patch("memsync.sync.harvest_sessions_batched", return_value=_batched()),
            patch("memsync.usage.append_run", side_effect=RuntimeError("disk on fire")),
        ):
            job_nightly_harvest(cfg)  # no exception
        assert "widget fact" in (memory_root / "GLOBAL_MEMORY.md").read_text(encoding="utf-8")
        assert _runs(memory_root) == []

    def test_recording_failure_does_not_mask_a_failing_job(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        with (
            patch(
                "memsync.sync.harvest_sessions_batched",
                side_effect=LLMError(MULTI_BACKEND_ERROR),
            ),
            patch("memsync.usage.append_run", side_effect=RuntimeError("disk on fire")),
        ):
            job_nightly_harvest(cfg)  # still returns quietly, as before

    def test_finish_swallows_everything(self, tmp_path):
        run = RunRecord("harvest", "scheduler", tmp_path)
        run.post_write = lambda outcome: (_ for _ in ()).throw(RuntimeError("hook"))
        run.finish()  # must not raise
        run.finish()  # and is idempotent


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------

class TestReasonPrivacy:
    def test_long_reason_is_truncated(self):
        out = sanitize_reason("claude_code: " + "x" * 5000)
        assert len(out) <= MAX_REASON_CHARS

    def test_whitespace_and_newlines_are_collapsed(self):
        assert "\n" not in sanitize_reason("a\n\n  b\tc")

    def test_exception_reasons_are_bounded(self):
        lines = ["All LLM backends failed:"] + [
            f"claude_code: {'y' * 2000}" for _ in range(30)
        ]
        reasons = reasons_from_exception(LLMError("\n".join(lines)))
        assert len(reasons) <= MAX_REASONS
        assert all(len(r) <= MAX_REASON_CHARS for r in reasons)

    def test_record_reasons_are_capped_when_written(self, tmp_path, host):
        run = RunRecord("harvest", "scheduler", tmp_path)
        run.fail(reasons=["z" * 1000] * 25)
        run.finish()
        (rec,) = _runs(tmp_path)
        assert len(rec["reasons"]) == MAX_REASONS
        assert all(len(r) <= MAX_REASON_CHARS for r in rec["reasons"])

    def test_multiline_stderr_stays_with_its_backend(self):
        message = (
            "All LLM backends failed:\n"
            "claude_code: exited 1\nstack line one\nstack line two\n"
            "ollama: refused"
        )
        reasons = reasons_from_exception(LLMError(message))
        assert len(reasons) == 2
        assert "stack line two" in reasons[0]


# ---------------------------------------------------------------------------
# CLI paths
# ---------------------------------------------------------------------------

def _harvest_args(**kwargs):
    defaults = {
        "project": None, "session": None, "all": True, "auto": True,
        "force": False, "dry_run": False, "model": None, "command": "harvest",
    }
    defaults.update(kwargs)

    class Namespace:
        pass

    ns = Namespace()
    for k, v in defaults.items():
        setattr(ns, k, v)
    return ns


class TestCliRunRecords:
    def test_harvest_auto_failure_is_recorded_and_exit_code_unchanged(
        self, daemon_cfg, host
    ):
        cfg, memory_root, _ = daemon_cfg
        with patch.object(
            cli, "harvest_sessions_batched", side_effect=LLMError(MULTI_BACKEND_ERROR)
        ):
            code = cmd_harvest(_harvest_args(), cfg)
        cli._finalize_run(code)

        assert code == 1  # unchanged behaviour
        (rec,) = _runs(memory_root)
        assert rec["outcome"] == "failed"
        assert rec["source"] == "auto"
        assert rec["sessions"] == 1  # pre-existing field preserved
        assert "duration_ms" in rec and "duration_s" in rec
        assert len(rec["reasons"]) == 3

    def test_harvest_success_and_sync_failure(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        with patch.object(cli, "harvest_sessions_batched", return_value=_batched()):
            code = cmd_harvest(_harvest_args(auto=False), cfg)
        cli._finalize_run(code, sync_report=[("error", "push failed — rejected")])

        assert code == 0
        (rec,) = _runs(memory_root)
        assert rec["outcome"] == "sync_failed"
        assert rec["source"] == "manual"
        assert "rejected" in rec["reasons"][0]

    def test_dry_run_writes_no_record(self, daemon_cfg, host):
        cfg, memory_root, _ = daemon_cfg
        code = cmd_harvest(_harvest_args(dry_run=True), cfg)
        cli._finalize_run(code)
        assert code == 0
        assert _runs(memory_root) == []

    def test_unhandled_exception_is_recorded_then_propagates(self, daemon_cfg, host, monkeypatch):
        cfg, memory_root, _ = daemon_cfg

        def _explode(args, config):
            cli._begin_run("harvest", memory_root, "auto", config)
            raise ValueError("boom")

        args = _harvest_args()
        args.func = _explode
        monkeypatch.setattr("sys.argv", ["memsync", "harvest"])
        monkeypatch.setattr(cli, "build_parser", lambda: type(
            "P", (), {"parse_args": lambda self: args}
        )())
        monkeypatch.setattr(cli.Config, "load", classmethod(lambda c: cfg))
        with pytest.raises(ValueError):
            cli.main()
        (rec,) = _runs(memory_root)
        assert rec["outcome"] == "failed"
        assert rec["error_class"] == "ValueError"


# ---------------------------------------------------------------------------
# Surfacing: status and doctor
# ---------------------------------------------------------------------------

class TestRecentRunsVerdict:
    def test_no_records_passes(self):
        ok, detail = recent_runs_verdict([])
        assert ok and "no run records yet" in detail

    def test_old_records_without_outcome_pass(self):
        ok, _ = recent_runs_verdict([
            {"ts": datetime.now(UTC).isoformat(), "machine": "widget-host",
             "command": "harvest_run", "sessions": 3, "errors": 3},
        ])
        assert ok

    def test_latest_failed_run_fails(self):
        ok, detail = recent_runs_verdict([
            _record("widget-host", "harvest", "ok", age_h=30),
            _record("widget-host", "harvest", "failed", age_h=2,
                    reasons=["claude_code: not logged in"]),
        ])
        assert not ok
        assert "widget-host" in detail and "harvest" in detail
        assert "claude_code: not logged in" in detail

    def test_recovered_run_passes(self):
        ok, _ = recent_runs_verdict([
            _record("widget-host", "harvest", "failed", age_h=30, reasons=["x"]),
            _record("widget-host", "harvest", "ok", age_h=2),
        ])
        assert ok

    def test_sync_failed_fails_on_any_machine(self):
        ok, detail = recent_runs_verdict([
            _record("gadget-laptop", "refresh", "ok"),
            _record("widget-host", "harvest", "sync_failed", reasons=["pull skipped"]),
        ])
        assert not ok and "widget-host" in detail

    def test_manual_failures_are_ignored(self):
        ok, _ = recent_runs_verdict([
            _record("gadget-laptop", "refresh", "failed", source="manual", reasons=["x"]),
        ])
        assert ok

    def test_stale_failures_age_out(self):
        ok, _ = recent_runs_verdict([
            _record("retired-box", "harvest", "failed", age_h=24 * 30, reasons=["x"]),
        ])
        assert ok


def _doctor_ready(memory_file, monkeypatch):
    config, tmp_path, global_memory = memory_file
    monkeypatch.setattr("memsync.cli.get_config_path", lambda: tmp_path / "config.toml")
    (tmp_path / "config.toml").write_text("[core]\n", encoding="utf-8")
    monkeypatch.setattr("memsync.cli._PID_FILE", tmp_path / "nonexistent.pid")
    monkeypatch.setattr(
        "memsync.cli._check_backend_readiness",
        lambda backend, _config: (True, f"{backend} ready"),
    )
    return config, global_memory.parent


class _DoctorArgs:
    probe = False


class TestDoctorAndStatus:
    def test_doctor_fails_on_latest_failed_run(self, memory_file, monkeypatch, capsys):
        config, memory_root = _doctor_ready(memory_file, monkeypatch)
        _write_log(memory_root, [
            _record("widget-host", "harvest", "failed", reasons=["claude_code: not logged in"]),
        ])
        cmd_doctor(_DoctorArgs(), config)
        out = capsys.readouterr().out
        recent = next(ln for ln in out.splitlines() if "Recent runs" in ln)
        assert "✗" in recent
        assert "widget-host" in recent and "not logged in" in recent

    def test_doctor_passes_with_no_records(self, memory_file, monkeypatch, capsys):
        config, _root = _doctor_ready(memory_file, monkeypatch)
        cmd_doctor(_DoctorArgs(), config)
        out = capsys.readouterr().out
        recent = next(ln for ln in out.splitlines() if "Recent runs" in ln)
        assert "✓" in recent and "no run records yet" in recent

    def test_status_shows_last_run_per_machine(self, memory_file, monkeypatch, capsys):
        config, tmp_path, global_memory = memory_file
        monkeypatch.setattr("memsync.cli.get_config_path", lambda: tmp_path / "config.toml")
        _write_log(global_memory.parent, [
            _record("widget-host", "harvest", "failed", age_h=30, reasons=["x"]),
            _record("widget-host", "harvest", "ok", age_h=3),
            _record("gadget-laptop", "refresh", "no_change", age_h=5),
        ])
        cmd_status(_DoctorArgs(), config)
        out = capsys.readouterr().out
        assert "Last runs:" in out
        lines = [ln for ln in out.splitlines() if "widget-host" in ln or "gadget-laptop" in ln]
        assert len(lines) == 2  # latest per machine and command, not every record
        assert any("widget-host" in ln and "harvest" in ln and "ok" in ln for ln in lines)
        assert any("gadget-laptop" in ln and "refresh" in ln and "no_change" in ln for ln in lines)
        assert any("3h ago" in ln for ln in lines)

    @pytest.mark.parametrize(
        ("counts", "expected"),
        [
            ((41, 26), "DIVERGED: 41 ahead, 26 behind"),
            ((3, 0), "3 ahead, 0 behind"),
            ((0, 0), "in sync with upstream"),
        ],
    )
    def test_status_reports_store_position(
        self, memory_file, monkeypatch, capsys, counts, expected
    ):
        config, tmp_path, _global_memory = memory_file
        monkeypatch.setattr("memsync.cli.get_config_path", lambda: tmp_path / "config.toml")
        monkeypatch.setattr("memsync.runlog.store_ahead_behind", lambda _root: counts)
        cmd_status(_DoctorArgs(), config)
        store_lines = [ln for ln in capsys.readouterr().out.splitlines()
                       if ln.startswith("Store:")]
        assert len(store_lines) == 1
        assert expected in store_lines[0]

    def test_status_silent_without_git_upstream(self, memory_file, monkeypatch, capsys):
        config, tmp_path, _global_memory = memory_file
        monkeypatch.setattr("memsync.cli.get_config_path", lambda: tmp_path / "config.toml")
        monkeypatch.setattr("memsync.runlog.store_ahead_behind", lambda _root: None)
        cmd_status(_DoctorArgs(), config)
        assert not any(ln.startswith("Store:") for ln in capsys.readouterr().out.splitlines())

    def test_format_last_runs_empty(self):
        assert format_last_runs([]) == []

    def test_latest_runs_ignores_non_run_commands(self):
        assert latest_runs([{"command": "harvest", "ts": datetime.now(UTC).isoformat()}]) == []
