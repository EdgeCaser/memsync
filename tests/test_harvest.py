from __future__ import annotations

import dataclasses
import json
import logging
import os
import platform
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from memsync.config import Config
from memsync.harvest import (
    HarvestIndexError,
    chunk_transcript,
    cwd_to_project_key,
    default_codex_sessions_dir,
    discover_sessions,
    find_latest_session,
    find_project_dir,
    is_codex_rollout,
    list_codex_sessions,
    list_sessions,
    load_harvested_index,
    read_codex_transcript,
    read_session_transcript,
    save_harvested_index,
)
from memsync.sync import (
    extract_candidates_from_chunk,
    harvest_memory_content,
    merge_candidates_into_memory,
)

SAMPLE_MEMORY = """\
<!-- memsync v0.2 -->
# Global Memory

## Identity & context
- Test user, product leader

## Current priorities
- Finish harvest feature

## Hard constraints
- Never rewrite from scratch
- Always backup before writing
"""


# ---------------------------------------------------------------------------
# cwd_to_project_key
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestCwdToProjectKey:
    def test_unix_path(self, tmp_path, monkeypatch):
        if platform.system() == "Windows":
            pytest.skip("Unix path test")
        p = Path("/Users/ian/projects/foo")
        assert cwd_to_project_key(p) == "-Users-ian-projects-foo"

    def test_leading_dash(self, tmp_path):
        if platform.system() == "Windows":
            pytest.skip("Unix path test")
        p = Path("/a/b/c")
        key = cwd_to_project_key(p)
        assert key.startswith("-")

    def test_nested_path(self):
        if platform.system() == "Windows":
            pytest.skip("Unix path test")
        p = Path("/Users/ian/Documents/GitHub/memsync")
        assert cwd_to_project_key(p) == "-Users-ian-Documents-GitHub-memsync"

    def test_spaces_in_path_unix(self):
        if platform.system() == "Windows":
            pytest.skip("Unix path test")
        p = Path("/Users/ian/Documents/Untitled Gods Book")
        assert cwd_to_project_key(p) == "-Users-ian-Documents-Untitled-Gods-Book"

    def test_spaces_in_path_windows(self, monkeypatch):
        if platform.system() != "Windows":
            pytest.skip("Windows path test")
        p = Path(r"C:\Users\ianfe\OneDrive\Documents\Untitled Gods Book")
        key = cwd_to_project_key(p)
        assert "Untitled-Gods-Book" in key
        assert " " not in key


# ---------------------------------------------------------------------------
# find_project_dir
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestFindProjectDir:
    def test_returns_path_when_exists(self, tmp_path):
        if platform.system() == "Windows":
            pytest.skip("Unix path test")
        cwd = Path("/Users/ian/projects/foo")
        key = "-Users-ian-projects-foo"
        project_dir = tmp_path / key
        project_dir.mkdir()
        result = find_project_dir(cwd, claude_projects_dir=tmp_path)
        assert result == project_dir

    def test_returns_none_when_missing(self, tmp_path):
        if platform.system() == "Windows":
            pytest.skip("Unix path test")
        cwd = Path("/Users/ian/projects/nonexistent")
        result = find_project_dir(cwd, claude_projects_dir=tmp_path)
        assert result is None


# ---------------------------------------------------------------------------
# list_sessions / find_latest_session
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestSessionDiscovery:
    def _make_session(self, directory: Path, name: str, mtime_offset: float = 0) -> Path:
        import time
        path = directory / f"{name}.jsonl"
        path.write_text('{"type":"user","message":{"role":"user","content":"hi"}}', encoding="utf-8")
        t = time.time() + mtime_offset
        import os
        os.utime(path, (t, t))
        return path

    def test_lists_jsonl_files(self, tmp_path):
        self._make_session(tmp_path, "aaa")
        self._make_session(tmp_path, "bbb")
        sessions = list_sessions(tmp_path)
        assert len(sessions) == 2

    def test_sorted_newest_first(self, tmp_path):
        older = self._make_session(tmp_path, "older", mtime_offset=-100)
        newer = self._make_session(tmp_path, "newer", mtime_offset=0)
        sessions = list_sessions(tmp_path)
        assert sessions[0].stem == "newer"
        assert sessions[1].stem == "older"

    def test_ignores_non_jsonl(self, tmp_path):
        (tmp_path / "notes.md").write_text("stuff")
        sessions = list_sessions(tmp_path)
        assert len(sessions) == 0

    def test_find_latest_returns_newest(self, tmp_path):
        self._make_session(tmp_path, "old", mtime_offset=-100)
        self._make_session(tmp_path, "new", mtime_offset=0)
        result = find_latest_session(tmp_path)
        assert result.stem == "new"

    def test_find_latest_skips_excluded(self, tmp_path):
        self._make_session(tmp_path, "old", mtime_offset=-100)
        self._make_session(tmp_path, "new", mtime_offset=0)
        result = find_latest_session(tmp_path, exclude={"new"})
        assert result.stem == "old"

    def test_find_latest_returns_none_when_all_excluded(self, tmp_path):
        self._make_session(tmp_path, "only", mtime_offset=0)
        result = find_latest_session(tmp_path, exclude={"only"})
        assert result is None

    def test_find_latest_returns_none_for_empty_dir(self, tmp_path):
        assert find_latest_session(tmp_path) is None


# ---------------------------------------------------------------------------
# read_session_transcript
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestReadSessionTranscript:
    def _write_jsonl(self, path: Path, entries: list[dict]) -> None:
        lines = [json.dumps(e) for e in entries]
        path.write_text("\n".join(lines), encoding="utf-8")

    def test_extracts_user_string_content(self, tmp_path):
        path = tmp_path / "session.jsonl"
        self._write_jsonl(path, [
            {"type": "user", "message": {"role": "user", "content": "Hello there"}},
        ])
        transcript, count = read_session_transcript(path)
        assert "Hello there" in transcript
        assert count == 1

    def test_extracts_assistant_text_blocks(self, tmp_path):
        path = tmp_path / "session.jsonl"
        self._write_jsonl(path, [
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Sure, I can help with that."}
            ]}},
        ])
        transcript, count = read_session_transcript(path)
        assert "Sure, I can help with that." in transcript
        assert count == 1

    def test_skips_tool_result_entries(self, tmp_path):
        path = tmp_path / "session.jsonl"
        self._write_jsonl(path, [
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "abc", "content": "file contents"}
            ]}},
        ])
        transcript, count = read_session_transcript(path)
        assert transcript == ""
        assert count == 0

    def test_skips_thinking_blocks(self, tmp_path):
        path = tmp_path / "session.jsonl"
        self._write_jsonl(path, [
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "Let me think..."},
                {"type": "text", "text": "Here is the answer."},
            ]}},
        ])
        transcript, count = read_session_transcript(path)
        assert "Let me think" not in transcript
        assert "Here is the answer" in transcript

    def test_skips_tool_use_blocks(self, tmp_path):
        path = tmp_path / "session.jsonl"
        self._write_jsonl(path, [
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "Read", "input": {}},
            ]}},
        ])
        transcript, count = read_session_transcript(path)
        assert transcript == ""
        assert count == 0

    def test_skips_non_message_entry_types(self, tmp_path):
        path = tmp_path / "session.jsonl"
        self._write_jsonl(path, [
            {"type": "file-history-snapshot", "snapshot": {}},
            {"type": "progress", "data": {}},
            {"type": "user", "message": {"role": "user", "content": "actual message"}},
        ])
        transcript, count = read_session_transcript(path)
        assert "actual message" in transcript
        assert count == 1

    def test_multi_turn_conversation(self, tmp_path):
        path = tmp_path / "session.jsonl"
        self._write_jsonl(path, [
            {"type": "user", "message": {"role": "user", "content": "What is X?"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "X is Y."}
            ]}},
            {"type": "user", "message": {"role": "user", "content": "Thanks!"}},
        ])
        transcript, count = read_session_transcript(path)
        assert "What is X?" in transcript
        assert "X is Y." in transcript
        assert "Thanks!" in transcript
        assert count == 3

    def test_empty_file_returns_empty(self, tmp_path):
        path = tmp_path / "session.jsonl"
        path.write_text("", encoding="utf-8")
        transcript, count = read_session_transcript(path)
        assert transcript == ""
        assert count == 0

    def test_handles_malformed_json_lines_gracefully(self, tmp_path):
        path = tmp_path / "session.jsonl"
        path.write_text(
            'not valid json\n'
            '{"type":"user","message":{"role":"user","content":"good line"}}\n',
            encoding="utf-8",
        )
        transcript, count = read_session_transcript(path)
        assert "good line" in transcript

    def test_skips_blank_lines_between_entries(self, tmp_path):
        entry = json.dumps({"type": "user", "message": {"role": "user", "content": "hello"}})
        path = tmp_path / "session.jsonl"
        path.write_text(f"{entry}\n\n{entry}\n", encoding="utf-8")
        transcript, count = read_session_transcript(path)
        assert count == 2


# ---------------------------------------------------------------------------
# Harvest index
# ---------------------------------------------------------------------------

@pytest.mark.smoke
class TestHarvestIndex:
    def test_returns_empty_dict_when_no_file(self, tmp_path):
        result = load_harvested_index(tmp_path)
        assert result == {}

    def test_round_trip(self, tmp_path):
        original = {"uuid-1": 42, "uuid-2": 7, "uuid-3": 100}
        save_harvested_index(tmp_path, original)
        loaded = load_harvested_index(tmp_path)
        assert loaded == original

    def test_corrupted_file_raises_rather_than_reading_as_empty(self, tmp_path):
        # An unreadable index must NOT look like "nothing harvested yet" — that
        # silently re-harvests the entire backlog at minutes per session.
        (tmp_path / "harvested.json").write_text("not json", encoding="utf-8")
        with pytest.raises(HarvestIndexError):
            load_harvested_index(tmp_path)

    def test_conflict_markers_are_named_in_the_error(self, tmp_path):
        # harvested.json is git-tracked and rewritten after every session, so a
        # merge conflict is its most likely corruption.
        (tmp_path / "harvested.json").write_text(
            '<<<<<<< HEAD\n{"a": 1}\n=======\n{"a": 2}\n>>>>>>> origin/master\n',
            encoding="utf-8",
        )
        with pytest.raises(HarvestIndexError, match="conflict markers"):
            load_harvested_index(tmp_path)

    def test_malformed_entries_are_logged_not_silent(self, tmp_path, caplog):
        (tmp_path / "harvested.json").write_text(
            '{"good": 5, "bad": "not-an-int"}', encoding="utf-8"
        )
        with caplog.at_level(logging.WARNING):
            result = load_harvested_index(tmp_path)
        assert result == {"good": 5}
        assert "malformed" in caplog.text

    def test_save_is_sorted(self, tmp_path):
        save_harvested_index(tmp_path, {"ccc": 1, "aaa": 2, "bbb": 3})
        raw = json.loads((tmp_path / "harvested.json").read_text(encoding="utf-8"))
        assert list(raw.keys()) == sorted(raw.keys())

    def test_migrates_old_list_format(self, tmp_path):
        # Old harvested.json was a list of stems
        (tmp_path / "harvested.json").write_text(
            '["uuid-a", "uuid-b"]', encoding="utf-8"
        )
        result = load_harvested_index(tmp_path)
        assert result == {"uuid-a": -1, "uuid-b": -1}

    def test_ignores_invalid_dict_entries(self, tmp_path):
        (tmp_path / "harvested.json").write_text(
            '{"good": 5, "bad": "not-an-int"}', encoding="utf-8"
        )
        result = load_harvested_index(tmp_path)
        assert result == {"good": 5}

    def test_unexpected_json_type_raises(self, tmp_path):
        (tmp_path / "harvested.json").write_text("null", encoding="utf-8")
        with pytest.raises(HarvestIndexError):
            load_harvested_index(tmp_path)

    def test_absent_index_is_still_empty_not_an_error(self, tmp_path):
        # The distinction the fix turns on: absent is legitimately empty.
        assert load_harvested_index(tmp_path) == {}


# ---------------------------------------------------------------------------
# harvest_memory_content (mocked API)
# ---------------------------------------------------------------------------

class TestHarvestMemoryContent:
    @staticmethod
    def _llm_result(text: str, truncated: bool = False) -> dict:
        """Return a call_llm-style result dict."""
        return {"text": text, "input_tokens": 10, "output_tokens": 20, "truncated": truncated}

    def test_returns_changed_true_when_content_differs(self):
        config = Config(harvest_chunk_tokens=0)
        updated = SAMPLE_MEMORY.replace("- Finish harvest feature", "- Finish harvest feature\n- Deploy to Pi")

        with patch("memsync.sync.call_llm", return_value=self._llm_result(updated)):
            result = harvest_memory_content("transcript text", SAMPLE_MEMORY, config)

        assert result["changed"] is True
        assert "Deploy to Pi" in result["updated_content"]

    def test_returns_changed_false_when_identical(self):
        config = Config(harvest_chunk_tokens=0)

        with patch("memsync.sync.call_llm", return_value=self._llm_result(SAMPLE_MEMORY)):
            result = harvest_memory_content("transcript text", SAMPLE_MEMORY, config)

        assert result["changed"] is False

    def test_uses_model_from_config(self):
        # Model selection is handled inside llm.py; sync.py just passes config through.
        config = Config(gemini_model="gemini-1.5-pro", harvest_chunk_tokens=0)

        with patch("memsync.sync.call_llm", return_value=self._llm_result(SAMPLE_MEMORY)) as mock_llm:
            harvest_memory_content("transcript", SAMPLE_MEMORY, config)

        _, _, _, passed_config = mock_llm.call_args.args
        assert passed_config.gemini_model == "gemini-1.5-pro"

    def test_detects_truncation(self):
        config = Config(harvest_chunk_tokens=0)

        with patch("memsync.sync.call_llm", return_value=self._llm_result(SAMPLE_MEMORY, truncated=True)):
            result = harvest_memory_content("transcript", SAMPLE_MEMORY, config)

        assert result["truncated"] is True

    def test_hard_constraints_enforced(self):
        config = Config(harvest_chunk_tokens=0)
        without_constraint = SAMPLE_MEMORY.replace("- Never rewrite from scratch\n", "")

        with patch("memsync.sync.call_llm", return_value=self._llm_result(without_constraint)):
            result = harvest_memory_content("transcript", SAMPLE_MEMORY, config)

        assert "Never rewrite from scratch" in result["updated_content"]


# ---------------------------------------------------------------------------
# chunk_transcript
# ---------------------------------------------------------------------------

from memsync.harvest import _TURN_SEPARATOR as SEPARATOR


def _make_transcript(*turns: str) -> str:
    return SEPARATOR.join(turns)


class TestChunkTranscript:
    def test_empty_returns_empty_list(self):
        assert chunk_transcript("", max_tokens=1000) == []
        assert chunk_transcript("   \n  ", max_tokens=1000) == []

    def test_short_transcript_is_single_chunk(self):
        t = _make_transcript("[USER]\nHello", "[ASSISTANT]\nHi there")
        chunks = chunk_transcript(t, max_tokens=1000)
        assert len(chunks) == 1
        assert chunks[0] == t

    def test_long_transcript_splits_into_multiple_chunks(self):
        # Each turn is ~30 chars; max_tokens=5 → max_chars=20. Forces a split after the first turn.
        turn_a = "[USER]\nHello there"      # 18 chars
        turn_b = "[ASSISTANT]\nHi back"     # 20 chars
        turn_c = "[USER]\nThanks a lot"     # 19 chars
        t = _make_transcript(turn_a, turn_b, turn_c)
        chunks = chunk_transcript(t, max_tokens=5)  # 20 chars max
        assert len(chunks) > 1

    def test_chunks_contain_only_whole_turns(self):
        turns = [f"[USER]\nMessage number {i}" for i in range(10)]
        t = _make_transcript(*turns)
        chunks = chunk_transcript(t, max_tokens=10)  # small to force many chunks
        # Recombine and confirm all turns are present
        recombined = SEPARATOR.join(chunks)
        assert recombined == t

    def test_oversized_single_turn_becomes_its_own_chunk(self):
        # A turn that alone exceeds max_chars is truncated, not dropped.
        long_turn = "[USER]\n" + "x" * 1000
        short_turn = "[USER]\nshort"
        t = _make_transcript(long_turn, short_turn)
        max_tokens = 10  # 40 chars — long_turn alone exceeds this
        chunks = chunk_transcript(t, max_tokens=max_tokens)
        assert len(chunks) == 2
        assert chunks[0].startswith(long_turn[: max_tokens * 4])
        assert "[TURN TRUNCATED" in chunks[0]
        assert short_turn in chunks[1]

    def test_single_oversized_turn_is_truncated_not_dropped(self):
        t = "[USER]\nJust one turn"
        chunks = chunk_transcript(t, max_tokens=1)  # 4 chars max
        assert len(chunks) == 1
        assert chunks[0].startswith(t[:4])
        assert "[TURN TRUNCATED" in chunks[0]

    def test_no_content_lost_across_chunk_boundary(self):
        turns = ["[USER]\nA", "[ASSISTANT]\nB", "[USER]\nC", "[ASSISTANT]\nD"]
        t = _make_transcript(*turns)
        # max_tokens=4 (16 chars) fits each turn (longest is 13 chars) but still forces splits
        chunks = chunk_transcript(t, max_tokens=4)
        recombined = SEPARATOR.join(chunks)
        for turn in turns:
            assert turn in recombined


# ---------------------------------------------------------------------------
# Two-phase chunked harvest
# ---------------------------------------------------------------------------

class TestChunkedHarvest:
    @staticmethod
    def _extract_result(candidates: str = "", tokens: int = 5) -> dict:
        return {"candidates": candidates, "input_tokens": tokens, "output_tokens": tokens}

    @staticmethod
    def _llm_result(text: str, truncated: bool = False) -> dict:
        return {"text": text, "input_tokens": 10, "output_tokens": 10, "truncated": truncated}

    def test_empty_transcript_returns_unchanged(self):
        config = Config(harvest_chunk_tokens=100)
        result = harvest_memory_content("", SAMPLE_MEMORY, config)
        assert result["changed"] is False
        assert result["input_tokens"] == 0

    def test_short_transcript_still_runs_extract_then_merge(self):
        # Transcript fits in one chunk → 1 extract call + 1 merge call = 2 total
        config = Config(harvest_chunk_tokens=6000)
        updated = SAMPLE_MEMORY.replace("- Finish harvest feature", "- Finish harvest feature\n- New item")
        call_count = []

        def fake_llm(backend, system, user, prefill, cfg):
            call_count.append(system[:20])
            if "scanning" in system.lower():
                # extract call → return a candidate fact
                return {"text": "- New item", "input_tokens": 5, "output_tokens": 5, "truncated": False}
            # merge call → return updated memory
            return {"text": updated, "input_tokens": 10, "output_tokens": 10, "truncated": False}

        with patch("memsync.sync.resolve_backends", return_value=[("codex", object())]):
            with patch("memsync.sync.call_llm_with_backend", side_effect=fake_llm):
                result = harvest_memory_content("[USER]\nDid a thing", SAMPLE_MEMORY, config)

        assert len(call_count) == 2
        assert result["changed"] is True

    def test_all_chunks_return_none_skips_merge(self):
        # When every chunk yields no candidates, merge should not be called.
        config = Config(harvest_chunk_tokens=6000)
        call_count = []

        def fake_llm(backend, system, user, prefill, cfg):
            call_count.append(1)
            return {"text": "NONE", "input_tokens": 3, "output_tokens": 1, "truncated": False}

        with patch("memsync.sync.resolve_backends", return_value=[("codex", object())]):
            with patch("memsync.sync.call_llm_with_backend", side_effect=fake_llm):
                result = harvest_memory_content("[USER]\nNothing important", SAMPLE_MEMORY, config)

        # Only the extract call(s) fired; no merge.
        assert len(call_count) == 1
        assert result["changed"] is False
        assert result["input_tokens"] > 0  # extract tokens still counted

    def test_multiple_chunks_each_call_extract(self):
        # Force 3 chunks with a tiny chunk size.
        turns = [f"[USER]\n{'word ' * 50}turn {i}" for i in range(3)]
        transcript = SEPARATOR.join(turns)
        config = Config(
            harvest_chunk_tokens=20,
            harvest_chunk_tokens_codex=20,
        )  # ~80 chars — each turn forces a new chunk

        extract_calls = []
        merge_calls = []
        updated = SAMPLE_MEMORY.replace("- Finish harvest feature", "- Finish harvest feature\n- Done")

        def fake_llm(backend, system, user, prefill, cfg):
            if "scanning" in system.lower():
                extract_calls.append(1)
                return {"text": "- Something happened", "input_tokens": 5, "output_tokens": 3, "truncated": False}
            merge_calls.append(1)
            return {"text": updated, "input_tokens": 10, "output_tokens": 10, "truncated": False}

        with patch("memsync.sync.resolve_backends", return_value=[("codex", object())]):
            with patch("memsync.sync.call_llm_with_backend", side_effect=fake_llm):
                result = harvest_memory_content(transcript, SAMPLE_MEMORY, config)

        assert len(extract_calls) == 3
        assert len(merge_calls) == 1
        assert result["changed"] is True
        # Token counts accumulate across all calls
        assert result["input_tokens"] == 3 * 5 + 10

    def test_extract_rechunks_for_smaller_fallback_backend(self):
        turns = [f"[USER]\n{'word ' * 25}turn {i}" for i in range(3)]
        transcript = SEPARATOR.join(turns)
        config = Config(
            harvest_chunk_tokens=100,
            harvest_chunk_tokens_codex=100,
            harvest_chunk_tokens_ollama=20,
            chunk_inter_call_sleep=0,
        )
        calls: list[tuple[str, str]] = []

        def fake_call(backend, system, user, prefill, cfg):
            calls.append((backend, user))
            if backend == "codex":
                raise RuntimeError("codex failed")
            return {
                "text": "- fact",
                "input_tokens": 3,
                "output_tokens": 2,
                "truncated": False,
                "backend": backend,
            }

        with patch("memsync.sync.resolve_backends", return_value=[("codex", object()), ("ollama", object())]):
            with patch("memsync.sync.call_llm_with_backend", side_effect=fake_call):
                result = extract_candidates_from_chunk(transcript, config)

        ollama_calls = [user for backend, user in calls if backend == "ollama"]
        assert len(ollama_calls) == 3
        assert result["backend"] == "ollama"
        assert result["chunks_processed"] == 3

    def test_merge_batches_for_smaller_fallback_backend(self):
        config = Config(
            harvest_chunk_tokens=100,
            harvest_chunk_tokens_codex=100,
            harvest_chunk_tokens_ollama=2,
            chunk_inter_call_sleep=0,
        )
        calls: list[str] = []

        def fake_call(backend, system, user, prefill, cfg):
            calls.append(backend)
            if backend == "codex":
                raise RuntimeError("codex failed")
            if "batch one" in user and "batch two" not in user:
                text = SAMPLE_MEMORY.replace(
                    "- Finish harvest feature",
                    "- Finish harvest feature\n- Added batch one",
                )
            else:
                text = SAMPLE_MEMORY.replace(
                    "- Finish harvest feature",
                    "- Finish harvest feature\n- Added batch one\n- Added batch two",
                )
            return {
                "text": text,
                "input_tokens": 4,
                "output_tokens": 3,
                "truncated": False,
                "backend": backend,
            }

        candidates = "- batch one\n- batch two\n"
        with patch("memsync.sync.resolve_backends", return_value=[("codex", object()), ("ollama", object())]):
            with patch("memsync.sync.call_llm_with_backend", side_effect=fake_call):
                result = merge_candidates_into_memory(candidates, SAMPLE_MEMORY, config)

        assert calls.count("ollama") == 2
        assert result["backend"] == "ollama"
        assert "Added batch two" in result["updated_content"]

    def test_hard_constraints_enforced_after_merge(self):
        config = Config(harvest_chunk_tokens=6000)
        without_constraint = SAMPLE_MEMORY.replace("- Never rewrite from scratch\n", "")

        def fake_llm(backend, system, user, prefill, cfg):
            if "scanning" in system.lower():
                return {"text": "- Some new fact", "input_tokens": 3, "output_tokens": 2, "truncated": False}
            return {"text": without_constraint, "input_tokens": 10, "output_tokens": 10, "truncated": False}

        with patch("memsync.sync.resolve_backends", return_value=[("codex", object())]):
            with patch("memsync.sync.call_llm_with_backend", side_effect=fake_llm):
                result = harvest_memory_content("[USER]\nSomething", SAMPLE_MEMORY, config)

        assert "Never rewrite from scratch" in result["updated_content"]

    def test_chunk_tokens_zero_uses_one_shot_path(self):
        # harvest_chunk_tokens=0 should call LLM exactly once (the original path).
        config = Config(harvest_chunk_tokens=0)
        call_count = []

        def fake_llm(system, user, prefill, cfg):
            call_count.append(1)
            return {"text": SAMPLE_MEMORY, "input_tokens": 10, "output_tokens": 5, "truncated": False}

        with patch("memsync.sync.call_llm", side_effect=fake_llm):
            harvest_memory_content("[USER]\nSomething", SAMPLE_MEMORY, config)

        assert len(call_count) == 1

    def test_merge_includes_archive_in_prompt_when_cold_provided(self):
        """Legacy (non-append-only) merge injects the cold archive into the LLM user prompt."""
        import dataclasses
        config = dataclasses.replace(Config(), harvest_append_only_cold=False)
        current_cold = "# Archive\n- something done\n"
        captured = []

        def fake_llm(backend, system, user, prefill, cfg):
            captured.append(user)
            return {"text": SAMPLE_MEMORY, "input_tokens": 5, "output_tokens": 5, "truncated": False}

        with patch("memsync.sync.resolve_backends", return_value=[("codex", object())]):
            with patch("memsync.sync.call_llm_with_backend", side_effect=fake_llm):
                merge_candidates_into_memory("- new fact\n", SAMPLE_MEMORY, config, current_cold)

        assert "COLD ARCHIVE" in captured[0]
        assert "something done" in captured[0]

    def test_append_only_merge_excludes_archive_and_appends_delta(self):
        """Append-only merge: archive is not fed into the prompt, and the cold delta is appended."""
        import dataclasses
        config = dataclasses.replace(Config(), harvest_append_only_cold=True)
        current_cold = "# Archive\n- old item\n"
        captured = []

        # Model returns updated hot plus ONE new entry to append under the cold delimiter.
        response = (
            "<!-- memsync:hot -->\n" + SAMPLE_MEMORY
            + "\n<!-- memsync:cold -->\n- newly archived item\n"
        )

        def fake_llm(backend, system, user, prefill, cfg):
            captured.append(user)
            return {"text": response, "input_tokens": 5, "output_tokens": 5, "truncated": False}

        with patch("memsync.sync.resolve_backends", return_value=[("codex", object())]):
            with patch("memsync.sync.call_llm_with_backend", side_effect=fake_llm):
                result = merge_candidates_into_memory("- new fact\n", SAMPLE_MEMORY, config, current_cold)

        assert "COLD ARCHIVE" not in captured[0]  # archive never enters the prompt
        assert "old item" in result["updated_cold"]  # existing archive preserved (append-only)
        assert "newly archived item" in result["updated_cold"]  # delta appended


class TestBatchedHarvest:
    """harvest_sessions_batched: extract per session, merge once."""

    def test_extracts_each_session_merges_once(self):
        from memsync.sync import harvest_sessions_batched

        # Pacing is exercised in test_paces_between_sessions; disable it
        # here so this test is not dominated by real sleeps.
        config = dataclasses.replace(Config(), chunk_inter_call_sleep=0)
        sessions = [("s1", "transcript one"), ("s2", "transcript two")]

        def fake_extract(transcript, cfg):
            return {
                "candidates": f"- fact from {transcript}",
                "truncated": False,
                "input_tokens": 1,
                "output_tokens": 1,
                "backend": "x",
                "chunks_processed": 1,
            }

        merge_calls = []

        def fake_merge(candidates, memory, cfg, cold):
            merge_calls.append(candidates)
            return {
                "updated_content": memory,
                "updated_cold": cold,
                "changed": True,
                "changed_hot": True,
                "changed_cold": False,
                "truncated": False,
                "malformed": False,
                "input_tokens": 2,
                "output_tokens": 2,
                "backend": "x",
            }

        with patch("memsync.sync.extract_candidates_from_chunk", side_effect=fake_extract):
            with patch("memsync.sync.merge_candidates_into_memory", side_effect=fake_merge):
                result = harvest_sessions_batched(sessions, "# Mem\n", config, "")

        assert len(merge_calls) == 1  # one merge for the whole batch
        assert "fact from transcript one" in merge_calls[0]
        assert "fact from transcript two" in merge_calls[0]
        assert set(result["harvested_ids"]) == {"s1", "s2"}

    def test_deadline_defers_remaining_sessions(self):
        from memsync.sync import harvest_sessions_batched

        config = Config()
        sessions = [("s1", "t1"), ("s2", "t2")]

        # A deadline already in the past → no extraction, no merge, nothing marked.
        with patch("memsync.sync.merge_candidates_into_memory") as fake_merge:
            result = harvest_sessions_batched(sessions, "# Mem\n", config, "", deadline=-1.0)

        fake_merge.assert_not_called()
        assert result["harvested_ids"] == []
        assert result["changed"] is False

    def test_failed_extraction_not_marked_harvested(self):
        from memsync.sync import harvest_sessions_batched

        # Pacing is exercised in test_paces_between_sessions; disable it
        # here so this test is not dominated by real sleeps.
        config = dataclasses.replace(Config(), chunk_inter_call_sleep=0)
        sessions = [("good", "t1"), ("bad", "t2")]

        def fake_extract(transcript, cfg):
            if transcript == "t2":
                raise RuntimeError("backend down")
            return {
                "candidates": "- a fact",
                "truncated": False,
                "input_tokens": 1,
                "output_tokens": 1,
                "backend": "x",
                "chunks_processed": 1,
            }

        def fake_merge(candidates, memory, cfg, cold):
            return {
                "updated_content": memory,
                "updated_cold": cold,
                "changed": True,
                "changed_hot": True,
                "changed_cold": False,
                "truncated": False,
                "malformed": False,
                "input_tokens": 0,
                "output_tokens": 0,
                "backend": "x",
            }

        with patch("memsync.sync.extract_candidates_from_chunk", side_effect=fake_extract):
            with patch("memsync.sync.merge_candidates_into_memory", side_effect=fake_merge):
                result = harvest_sessions_batched(sessions, "# Mem\n", config, "")

        assert "good" in result["harvested_ids"]
        assert "bad" not in result["harvested_ids"]  # failed extraction retries next run
        # A silent retry is how two nights of dead harvests went unnoticed, so
        # the reason has to travel back to the caller, not just the log.
        assert [sid for sid, _ in result["failed_ids"]] == ["bad"]
        assert "backend down" in result["failed_ids"][0][1]

    def _ok_extract(self, transcript, cfg):
        return {
            "candidates": "- a fact",
            "truncated": False,
            "input_tokens": 1,
            "output_tokens": 1,
            "backend": "x",
            "chunks_processed": 1,
        }

    def _ok_merge(self, candidates, memory, cfg, cold):
        return {
            "updated_content": memory,
            "updated_cold": cold,
            "changed": True,
            "changed_hot": True,
            "changed_cold": False,
            "truncated": False,
            "malformed": False,
            "input_tokens": 0,
            "output_tokens": 0,
            "backend": "x",
        }

    def test_on_session_observes_every_outcome(self):
        from memsync.sync import harvest_sessions_batched

        # Pacing is exercised in test_paces_between_sessions; disable it
        # here so this test is not dominated by real sleeps.
        config = dataclasses.replace(Config(), chunk_inter_call_sleep=0)
        sessions = [("ok", "t1"), ("bad", "t2"), ("blank", "   ")]

        def fake_extract(transcript, cfg):
            if transcript == "t2":
                raise RuntimeError("nope")
            return self._ok_extract(transcript, cfg)

        seen: list[tuple[str, str]] = []
        with patch("memsync.sync.extract_candidates_from_chunk", side_effect=fake_extract):
            with patch("memsync.sync.merge_candidates_into_memory", side_effect=self._ok_merge):
                harvest_sessions_batched(
                    sessions, "# Mem\n", config, "",
                    on_session=lambda sid, ext, ms, status: seen.append((sid, status)),
                )

        assert seen == [("ok", "extracted"), ("bad", "failed"), ("blank", "empty")]

    def test_deferred_sessions_are_observed(self):
        # The caller has to be able to say "these were not attempted", otherwise
        # a truncated run looks identical to a complete one.
        from memsync.sync import harvest_sessions_batched

        config = Config()
        seen: list[tuple[str, str]] = []
        with patch("memsync.sync.merge_candidates_into_memory"):
            harvest_sessions_batched(
                [("s1", "t1"), ("s2", "t2")], "# Mem\n", config, "", deadline=-1.0,
                on_session=lambda sid, ext, ms, status: seen.append((sid, status)),
            )

        assert seen == [("s1", "deferred"), ("s2", "deferred")]

    def test_paces_between_sessions(self):
        # Batching removed the per-session call boundary that used to space
        # these out; extraction is now the only thing looping over backends.
        from memsync.sync import harvest_sessions_batched

        config = dataclasses.replace(Config(), chunk_inter_call_sleep=7)
        sleeps: list[float] = []
        with patch("memsync.sync.extract_candidates_from_chunk", side_effect=self._ok_extract):
            with patch("memsync.sync.merge_candidates_into_memory", side_effect=self._ok_merge):
                with patch("time.sleep", side_effect=sleeps.append):
                    harvest_sessions_batched(
                        [("s1", "t1"), ("s2", "t2"), ("s3", "t3")], "# Mem\n", config, "",
                    )

        assert sleeps == [7, 7]  # between sessions, not before the first

    def test_empty_sessions_do_not_trigger_pacing(self):
        from memsync.sync import harvest_sessions_batched

        config = dataclasses.replace(Config(), chunk_inter_call_sleep=7)
        sleeps: list[float] = []
        with patch("memsync.sync.extract_candidates_from_chunk", side_effect=self._ok_extract):
            with patch("memsync.sync.merge_candidates_into_memory", side_effect=self._ok_merge):
                with patch("time.sleep", side_effect=sleeps.append):
                    harvest_sessions_batched(
                        [("blank", "  "), ("s1", "t1")], "# Mem\n", config, "",
                    )

        assert sleeps == []  # an empty transcript issues no call to pace against

    def test_merge_ms_times_the_merge_not_the_whole_batch(self):
        # The first batched run recorded a "738s merge" inside a 742s run. The
        # caller was timing the outer call and labelling the total "merge", so
        # the number named one thing and measured another — the same defect
        # this audit keeps finding. merge_ms must exclude extraction.
        import time as _time
        from memsync.sync import harvest_sessions_batched

        config = dataclasses.replace(Config(), chunk_inter_call_sleep=0)

        def slow_extract(transcript, cfg):
            _time.sleep(0.05)
            return self._ok_extract(transcript, cfg)

        def fast_merge(candidates, memory, cfg, cold):
            return self._ok_merge(candidates, memory, cfg, cold)

        with patch("memsync.sync.extract_candidates_from_chunk", side_effect=slow_extract):
            with patch("memsync.sync.merge_candidates_into_memory", side_effect=fast_merge):
                result = harvest_sessions_batched(
                    [("a", "t"), ("b", "t"), ("c", "t")], "# Mem\n", config, "",
                )

        # 3 x 50ms of extraction must not be attributed to the merge.
        assert result["extract_ms"] >= 100
        assert result["merge_ms"] < result["extract_ms"]

    def test_no_merge_reports_zero_not_a_fast_merge(self):
        from memsync.sync import harvest_sessions_batched

        config = dataclasses.replace(Config(), chunk_inter_call_sleep=0)

        def empty_extract(transcript, cfg):
            return {"candidates": "", "truncated": False, "input_tokens": 0,
                    "output_tokens": 0, "backend": "x", "chunks_processed": 1}

        with patch("memsync.sync.extract_candidates_from_chunk", side_effect=empty_extract):
            with patch("memsync.sync.merge_candidates_into_memory") as merge:
                result = harvest_sessions_batched([("a", "t")], "# Mem\n", config, "")

        merge.assert_not_called()
        assert result["merge_ms"] == 0

    def test_a_raising_observer_does_not_take_down_the_harvest(self):
        from memsync.sync import harvest_sessions_batched

        config = Config()

        def boom(*a, **kw):
            raise RuntimeError("observer exploded")

        with patch("memsync.sync.extract_candidates_from_chunk", side_effect=self._ok_extract):
            with patch("memsync.sync.merge_candidates_into_memory", side_effect=self._ok_merge):
                result = harvest_sessions_batched(
                    [("s1", "t1")], "# Mem\n", config, "", on_session=boom,
                )

        assert result["harvested_ids"] == ["s1"]


# ---------------------------------------------------------------------------
# Codex rollouts (all fixtures synthetic: a made-up "Widget Factory" thread)
# ---------------------------------------------------------------------------

_INTERACTIVE_META = {"id": "t-1", "source": "vscode", "originator": "Codex Desktop"}
_GUARDIAN_META = {"id": "t-g", "source": {"subagent": {"other": "guardian"}}}
_SPAWN_META = {"id": "t-s", "source": {"subagent": {"thread_spawn": {"parent": "t-1"}}}}
_EXEC_META = {"id": "t-e", "source": "exec", "originator": "codex_exec"}


def _write_rollout(path: Path, meta: dict, items: list[dict]) -> Path:
    """Write a session_meta line followed by one line per item."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"timestamp": "2026-01-01T00:00:00Z", "type": "session_meta",
              "payload": meta, "ordinal": 0}]
    for n, item in enumerate(items, start=1):
        lines.append({"timestamp": "2026-01-01T00:00:00Z", "type": item["type"],
                      "payload": item["payload"], "ordinal": n})
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return path


def _msg(role: str, *parts, phase: str | None = None) -> dict:
    payload: dict = {"type": "message", "role": role, "content": list(parts)}
    if phase:
        payload["phase"] = phase
    return {"type": "response_item", "payload": payload}


def _user(text: str) -> dict:
    return _msg("user", {"type": "input_text", "text": text})


def _assistant(text: str, phase: str = "final_answer") -> dict:
    return _msg("assistant", {"type": "output_text", "text": text}, phase=phase)


def _rollout_name(stamp: str) -> str:
    return f"rollout-2026-01-01T{stamp}-0000-0000-0000-000000000000.jsonl"


class TestIsCodexRollout:
    def test_matches_rollout_jsonl(self):
        assert is_codex_rollout(Path("sessions/2026/01/01/rollout-abc.jsonl"))

    def test_rejects_claude_session_and_zst(self):
        assert not is_codex_rollout(Path("0b1c2d3e-uuid.jsonl"))
        assert not is_codex_rollout(Path("rollout-abc.jsonl.zst"))


class TestListCodexSessions:
    def test_finds_nested_rollouts_newest_first(self, tmp_path):
        old = _write_rollout(tmp_path / "2026/01/01" / _rollout_name("10"), _INTERACTIVE_META, [])
        new = _write_rollout(tmp_path / "2026/02/03" / _rollout_name("11"), _INTERACTIVE_META, [])
        os.utime(old, (1_000, 1_000))
        os.utime(new, (2_000, 2_000))
        assert list_codex_sessions(tmp_path) == [new, old]

    def test_missing_root_returns_empty(self, tmp_path):
        assert list_codex_sessions(tmp_path / "nope") == []

    def test_skips_guardian_spawn_and_exec(self, tmp_path):
        keep = _write_rollout(tmp_path / _rollout_name("01"), _INTERACTIVE_META, [])
        _write_rollout(tmp_path / _rollout_name("02"), _GUARDIAN_META, [])
        _write_rollout(tmp_path / _rollout_name("03"), _SPAWN_META, [])
        _write_rollout(tmp_path / _rollout_name("04"), _EXEC_META, [])
        assert list_codex_sessions(tmp_path) == [keep]

    def test_skips_exec_runs_started_through_codex_desktop(self, tmp_path):
        # Scripted runs launched via Codex Desktop: originator is not
        # "codex_exec", so only the source tells them apart from a conversation.
        keep = _write_rollout(tmp_path / _rollout_name("01"), _INTERACTIVE_META, [])
        _write_rollout(
            tmp_path / _rollout_name("02"),
            {"id": "t-d", "source": "exec", "originator": "Codex Desktop"},
            [],
        )
        assert list_codex_sessions(tmp_path) == [keep]

    def test_keeps_cli_and_skips_unknown_sources(self, tmp_path):
        cli = _write_rollout(
            tmp_path / _rollout_name("01"), {"id": "t-c", "source": "cli"}, []
        )
        _write_rollout(tmp_path / _rollout_name("02"), {"id": "t-m", "source": "mcp"}, [])
        _write_rollout(tmp_path / _rollout_name("03"), {"id": "t-n"}, [])
        assert list_codex_sessions(tmp_path) == [cli]

    def test_skips_missing_empty_and_malformed_first_line(self, tmp_path):
        keep = _write_rollout(tmp_path / _rollout_name("01"), _INTERACTIVE_META, [])
        (tmp_path / _rollout_name("02")).write_text("", encoding="utf-8")
        (tmp_path / _rollout_name("03")).write_text("{not json\n", encoding="utf-8")
        (tmp_path / _rollout_name("04")).write_text(
            json.dumps({"type": "response_item", "payload": {}}) + "\n", encoding="utf-8"
        )
        (tmp_path / _rollout_name("05")).write_text("[1, 2]\n", encoding="utf-8")
        assert list_codex_sessions(tmp_path) == [keep]

    def test_ignores_archived_sessions_and_zst(self, tmp_path):
        sessions = tmp_path / "sessions"
        keep = _write_rollout(sessions / _rollout_name("01"), _INTERACTIVE_META, [])
        _write_rollout(sessions / "archived_sessions" / _rollout_name("02"), _INTERACTIVE_META, [])
        (sessions / (_rollout_name("03") + ".zst")).write_bytes(b"\x28\xb5\x2f\xfd")
        assert list_codex_sessions(sessions) == [keep]

    def test_default_dir_honors_codex_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "ch"))
        assert default_codex_sessions_dir() == tmp_path / "ch" / "sessions"

    def test_default_dir_falls_back_to_home(self, monkeypatch):
        monkeypatch.delenv("CODEX_HOME", raising=False)
        assert default_codex_sessions_dir() == Path("~/.codex").expanduser() / "sessions"


class TestReadCodexTranscript:
    def _read(self, tmp_path, items):
        path = _write_rollout(tmp_path / _rollout_name("01"), _INTERACTIVE_META, items)
        return read_codex_transcript(path)

    def test_keeps_user_text_and_both_assistant_phases(self, tmp_path):
        text, count = self._read(tmp_path, [
            _user("Why is the Widget Factory line 2 slow?"),
            _assistant("Checking the conveyor logs.", phase="commentary"),
            _assistant("Line 2 stalls on the paint step.", phase="final_answer"),
        ])
        assert count == 3
        turns = text.split(SEPARATOR)
        assert turns[0] == "[USER]\nWhy is the Widget Factory line 2 slow?"
        assert turns[1] == "[ASSISTANT]\nChecking the conveyor logs."
        assert turns[2] == "[ASSISTANT]\nLine 2 stalls on the paint step."

    def test_drops_non_message_noise(self, tmp_path):
        text, count = self._read(tmp_path, [
            _msg("developer", {"type": "input_text", "text": "permissions scaffolding"}),
            {"type": "response_item", "payload": {"type": "reasoning", "summary": []}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "shell"}},
            {"type": "response_item", "payload": {"type": "function_call_output", "output": "x"}},
            {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "patch"}},
            {"type": "response_item", "payload": {"type": "agent_message", "text": "hi"}},
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "compacted", "payload": {"message": "summary"}},
            {"type": "turn_context", "payload": {}},
            _user("Real question about the Widget Factory."),
        ])
        assert count == 1
        assert text == "[USER]\nReal question about the Widget Factory."

    def test_whole_tag_user_parts_dropped(self, tmp_path):
        text, count = self._read(tmp_path, [
            _user("<environment_context>\n<cwd>/widgets</cwd>\n</environment_context>"),
            _user("<external_codex_apps_open_page>page</external_codex_apps_open_page>"),
            _user("Ship the widget."),
        ])
        assert count == 1
        assert "environment_context" not in text
        assert "Ship the widget." in text

    def test_question_reply_is_unwrapped(self, tmp_path):
        text, count = self._read(tmp_path, [
            _user("<send_user_message_question_reply>\n  Use the blue widget.\n"
                  "</send_user_message_question_reply>"),
        ])
        assert count == 1
        assert text == "[USER]\nUse the blue widget."

    def test_empty_question_reply_emits_no_turn(self, tmp_path):
        _, count = self._read(tmp_path, [
            _user("<send_user_message_question_reply>  </send_user_message_question_reply>"),
        ])
        assert count == 0

    @pytest.mark.parametrize("header", [
        "# AGENTS.md instructions for /widgets\n\nbe nice",
        "# Files mentioned by the user\n\nwidget.py",
        "## Referenced files\n\nwidget.py body",
        "# ROLE\nYou are a widget inspector.",
    ])
    def test_injected_header_parts_dropped(self, tmp_path, header):
        text, count = self._read(tmp_path, [_user(header), _user("Actual ask.")])
        assert count == 1
        assert text == "[USER]\nActual ask."

    def test_mid_sentence_tag_mention_kept(self, tmp_path):
        text, count = self._read(tmp_path, [
            _user("Why does the <environment_context> block show up twice?"),
        ])
        assert count == 1
        assert "<environment_context>" in text

    def test_all_injected_message_produces_no_turn(self, tmp_path):
        _, count = self._read(tmp_path, [
            _msg("user",
                 {"type": "input_text", "text": "# AGENTS.md instructions"},
                 {"type": "input_text", "text": "<environment_context>x</environment_context>"},
                 {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}),
        ])
        assert count == 0

    def test_multi_part_message_joined_with_newline(self, tmp_path):
        text, count = self._read(tmp_path, [
            _msg("user",
                 {"type": "input_text", "text": "First part."},
                 {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
                 "not a dict",
                 {"type": "input_text", "text": "Second part."}),
        ])
        assert count == 1
        assert text == "[USER]\nFirst part.\nSecond part."

    def test_malformed_and_blank_lines_skipped(self, tmp_path):
        path = _write_rollout(tmp_path / _rollout_name("01"), _INTERACTIVE_META,
                              [_user("Before.")])
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n{broken json\n")
            f.write(json.dumps({"type": "response_item", "payload": {
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "After."}]}}) + "\n")
        text, count = read_codex_transcript(path)
        assert count == 2
        assert "Before." in text and "After." in text

    def test_count_grows_when_thread_resumes(self, tmp_path):
        path = _write_rollout(tmp_path / _rollout_name("01"), _INTERACTIVE_META,
                              [_user("One."), _assistant("Two.")])
        assert read_codex_transcript(path)[1] == 2
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"timestamp": "t", "type": "response_item", "ordinal": 9,
                                "payload": _user("Three.")["payload"]}) + "\n")
        assert read_codex_transcript(path)[1] == 3


class TestReadSessionTranscriptDispatch:
    def test_rollout_routes_to_codex_parser(self, tmp_path):
        path = _write_rollout(tmp_path / _rollout_name("01"), _INTERACTIVE_META,
                              [_user("<environment_context>x</environment_context>"),
                               _assistant("Widget answer.")])
        text, count = read_session_transcript(path)
        assert (text, count) == ("[ASSISTANT]\nWidget answer.", 1)

    def test_non_rollout_routes_to_claude_parser(self, tmp_path):
        path = tmp_path / "abc.jsonl"
        path.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "hello"}}) + "\n",
            encoding="utf-8",
        )
        assert read_session_transcript(path) == ("[USER]\nhello", 1)


class TestDiscoverSessions:
    @staticmethod
    def _claude(root: Path, project: str, stem: str) -> Path:
        path = root / project / f"{stem}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n",
            encoding="utf-8",
        )
        return path

    def test_one_claude_and_one_codex_claude_leads(self, tmp_path):
        claude = self._claude(tmp_path / "projects", "widget-factory", "uuid-a")
        codex = _write_rollout(tmp_path / "codex" / "2026/01/01" / _rollout_name("01"),
                               _INTERACTIVE_META, [_user("Widget question.")])
        found = discover_sessions([tmp_path / "projects"], [tmp_path / "codex"], {},
                                  include_grown=False)
        assert found == [claude, codex]

    def _codex_sessions(self, tmp_path: Path, n: int) -> list[Path]:
        return [
            _write_rollout(tmp_path / "codex" / "2026/01/01" / _rollout_name(f"{i:02d}"),
                           _INTERACTIVE_META, [_user("Widget question.")])
            for i in range(n)
        ]

    def test_claude_and_codex_alternate(self, tmp_path):
        root = tmp_path / "projects"
        for c in "abc":
            self._claude(root, "widget-factory", f"uuid-{c}")
        self._codex_sessions(tmp_path, 2)
        found = discover_sessions([root], [tmp_path / "codex"], {}, include_grown=False)
        claude_order = list_sessions(root / "widget-factory")
        codex_order = list_codex_sessions(tmp_path / "codex")
        assert len(claude_order) == 3 and len(codex_order) == 2
        assert found == [claude_order[0], codex_order[0], claude_order[1], codex_order[1],
                         claude_order[2]]

    def test_codex_not_starved_by_claude_backlog_over_cap(self, tmp_path):
        root = tmp_path / "projects"
        for i in range(10):
            self._claude(root, "widget-factory", f"uuid-{i:02d}")
        codex = set(self._codex_sessions(tmp_path, 2))
        found = discover_sessions([root], [tmp_path / "codex"], {}, include_grown=False)
        cap = 4
        assert len(found) == 12
        assert codex & set(found[:cap])

    def test_claude_only_keeps_existing_order(self, tmp_path):
        root = tmp_path / "projects"
        for stem in ("uuid-a", "uuid-b", "uuid-c"):
            self._claude(root, "widget-factory", stem)
        found = discover_sessions([root], [], {}, include_grown=False)
        assert found == list_sessions(root / "widget-factory")
        assert len(found) == 3

    def test_codex_only_keeps_existing_order(self, tmp_path):
        self._codex_sessions(tmp_path, 3)
        found = discover_sessions([], [tmp_path / "codex"], {}, include_grown=False)
        assert found == list_codex_sessions(tmp_path / "codex")
        assert len(found) == 3

    def test_same_claude_stem_under_two_roots_is_returned_once(self, tmp_path):
        self._claude(tmp_path / "p1", "widget-factory", "uuid-a")
        self._claude(tmp_path / "p2", "widget-factory", "uuid-a")
        self._codex_sessions(tmp_path, 1)
        found = discover_sessions([tmp_path / "p1", tmp_path / "p2"], [tmp_path / "codex"],
                                  {}, include_grown=False)
        assert [p.stem for p in found].count("uuid-a") == 1
        assert len(found) == 2

    def test_codex_subagents_are_not_discovered(self, tmp_path):
        _write_rollout(tmp_path / "codex" / _rollout_name("01"), _GUARDIAN_META, [])
        assert discover_sessions([], [tmp_path / "codex"], {}, include_grown=False) == []

    def test_missing_roots_are_skipped(self, tmp_path):
        assert discover_sessions([tmp_path / "nope"], [tmp_path / "nada"], {},
                                 include_grown=True) == []

    def test_harvested_stems_are_skipped(self, tmp_path):
        rollout = _write_rollout(tmp_path / "codex" / _rollout_name("01"),
                                 _INTERACTIVE_META, [_user("Widget question.")])
        harvested = {rollout.stem: 1}
        assert discover_sessions([], [tmp_path / "codex"], harvested,
                                 include_grown=False) == []

    def test_grown_rollout_is_requeued_only_when_asked(self, tmp_path):
        # Codex appends to the same rollout when a thread resumes.
        rollout = _write_rollout(tmp_path / "codex" / _rollout_name("01"), _INTERACTIVE_META,
                                 [_user("Widget question."), _assistant("Widget answer.")])
        harvested = {rollout.stem: 1}
        assert discover_sessions([], [tmp_path / "codex"], harvested,
                                 include_grown=True) == [rollout]
        assert discover_sessions([], [tmp_path / "codex"], harvested,
                                 include_grown=False) == []

    def test_same_stem_under_two_roots_is_returned_once(self, tmp_path):
        first = _write_rollout(tmp_path / "a" / _rollout_name("01"), _INTERACTIVE_META, [])
        _write_rollout(tmp_path / "b" / _rollout_name("01"), _INTERACTIVE_META, [])
        found = discover_sessions([], [tmp_path / "a", tmp_path / "b"], {},
                                  include_grown=False)
        assert found == [first]
