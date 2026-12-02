"""
Specific failure reasons for refresh runs that end in a truncated or malformed
model response (exit codes 5 and 6).

Before this, main() recorded only the generic "exit code 5" / "exit code 6"
because the command returned without calling RunRecord.fail(). These tests run
the real `memsync refresh` entry point (cli.main) against a synthetic store, so
they cover the path from the command's return through _finalize_run to the
usage.jsonl record.

Fixtures are synthetic. The LLM layer is patched to fail the test if anything
reaches it, and refresh_memory_content itself is mocked to return the canned
truncated or malformed result.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from memsync import cli
from memsync.config import Config, DaemonConfig
from memsync.usage import load_usage

SYNTHETIC_NOTES = "synthetic widget note for the refresh test"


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
def store_cfg(tmp_path: Path) -> tuple[Config, Path]:
    sync_root = tmp_path / "sync"
    memory_root = sync_root / ".claude-memory"
    (memory_root / "sessions").mkdir(parents=True)
    (memory_root / "backups").mkdir(parents=True)
    (memory_root / "GLOBAL_MEMORY.md").write_text(
        "# Global Memory\n\n## Hard constraints\n- Always test\n", encoding="utf-8"
    )
    cfg = Config(
        provider="custom",
        sync_root=sync_root,
        claude_md_target=tmp_path / "claude" / "CLAUDE.md",
        codex_agents_target=tmp_path / "AGENTS.md",
        daemon=DaemonConfig(enabled=False, backup_mirror_path=""),
        git_enabled=False,
    )
    return cfg, memory_root


def _run_refresh(cfg: Config, mock_result: dict) -> int:
    """Run `memsync refresh --notes ...` through cli.main() and return the exit code."""
    argv = ["memsync", "refresh", "--notes", SYNTHETIC_NOTES]
    with (
        patch.object(sys, "argv", argv),
        patch.object(Config, "load", return_value=cfg),
        patch("memsync.cli.refresh_memory_content", return_value=mock_result),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli.main()
    return excinfo.value.code


def _refresh_runs(memory_root: Path) -> list[dict]:
    return [e for e in load_usage(memory_root) if e.get("command") == "refresh_run"]


def _base(**over) -> dict:
    base = {
        "changed": False, "changed_cold": False, "updated_content": "",
        "truncated": False, "malformed": False,
        "input_tokens": 0, "output_tokens": 0,
    }
    base.update(over)
    return base


class TestTruncatedRefreshReason:
    def test_truncated_response_records_specific_reason(self, store_cfg, host):
        cfg, memory_root = store_cfg
        code = _run_refresh(cfg, _base(truncated=True))

        assert code == 5
        (rec,) = _refresh_runs(memory_root)
        assert rec["outcome"] == "failed"
        assert rec["error_class"] == "TruncatedResponse"
        assert rec["reasons"] == ["LLM response truncated (hit max_tokens)"]
        assert not rec["reasons"][0].startswith("exit code")

    def test_reason_carries_no_note_or_memory_content(self, store_cfg, host):
        cfg, memory_root = store_cfg
        _run_refresh(cfg, _base(truncated=True, updated_content="secret memory body"))

        (rec,) = _refresh_runs(memory_root)
        assert "widget" not in " ".join(rec["reasons"])
        assert "secret memory body" not in " ".join(rec["reasons"])


class TestMalformedRefreshReason:
    def test_malformed_response_records_specific_reason(self, store_cfg, host):
        cfg, memory_root = store_cfg
        code = _run_refresh(
            cfg, _base(malformed=True, updated_content="Sorry, I cannot do that.")
        )

        assert code == 6
        (rec,) = _refresh_runs(memory_root)
        assert rec["outcome"] == "failed"
        assert rec["error_class"] == "MalformedResponse"
        assert len(rec["reasons"]) == 1
        assert rec["reasons"][0].startswith("LLM response malformed:")
        assert not rec["reasons"][0].startswith("exit code")

    def test_malformed_reason_does_not_echo_raw_response(self, store_cfg, host):
        cfg, memory_root = store_cfg
        _run_refresh(cfg, _base(malformed=True, updated_content="Sorry, I cannot do that."))

        (rec,) = _refresh_runs(memory_root)
        assert "Sorry" not in " ".join(rec["reasons"])
