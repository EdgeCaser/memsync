from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import patch

from memsync.config import Config
from memsync.llm import (
    _call_claude_code,
    _call_codex,
    _call_gemini,
    _call_ollama,
    _warmup_ollama_model,
    no_window_kwargs,
)


class TestClaudeCodeBackend:
    @staticmethod
    def _run_with_config(config: Config) -> list:
        captured: dict = {}

        class Result:
            returncode = 0
            stdout = b"ok"
            stderr = b""

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return Result()

        with patch("memsync.llm._resolve_cli_path", return_value="claude"):
            with patch("memsync.llm.subprocess.run", side_effect=fake_run):
                _call_claude_code("SYSTEM", "USER", "", config)

        return captured["cmd"]

    def test_pins_model_and_effort_from_config(self):
        cmd = self._run_with_config(Config())
        model_idx = cmd.index("--model")
        assert cmd[model_idx + 1] == "haiku"
        effort_idx = cmd.index("--effort")
        assert cmd[effort_idx + 1] == "low"

    def test_empty_config_inherits_cli_defaults(self):
        cmd = self._run_with_config(
            Config(claude_code_model="", claude_code_effort="")
        )
        assert "--model" not in cmd
        assert "--effort" not in cmd

    def test_loads_no_mcp_servers(self):
        # `--tools ""` disables built-in tools but does not stop the CLI booting
        # the user's MCP servers, which it does on every call. On the Pi that
        # meant each harvest chunk spawned chrome-devtools, playwright and slack
        # servers to do a text summarisation. --strict-mcp-config limits MCP to
        # what --mcp-config names, and nothing names anything.
        cmd = self._run_with_config(Config())
        assert "--strict-mcp-config" in cmd
        assert "--mcp-config" not in cmd

    def test_no_session_persistence_flag_is_passed(self):
        """
        memsync's own merge/harvest prompts must not be written as Claude Code
        transcripts. Without --no-session-persistence the CLI saves each call to
        ~/.claude/projects, and `memsync harvest` later sweeps that directory as
        user work, so memsync's prompts would be ingested back into memory as if
        the user had said them (self-ingestion). The fake path never launches a
        real process: subprocess.run is mocked, and if the mock were bypassed the
        nonexistent binary would fail the call instead of running claude.
        """
        captured: dict = {}

        class Result:
            returncode = 0
            stdout = b"ok"
            stderr = b""

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return Result()

        fake_path = "/nonexistent/fake-claude-for-test"
        with patch("memsync.llm._resolve_cli_path", return_value=fake_path):
            with patch("memsync.llm.subprocess.run", side_effect=fake_run) as mocked_run:
                _call_claude_code("SYSTEM", "USER", "", Config())

        assert mocked_run.call_count == 1
        assert "cmd" in captured
        assert "--no-session-persistence" in captured["cmd"]


class TestStderrExcerpt:
    """
    A failing CLI's stderr goes into the exception message, which is aggregated
    across backends and printed once per session. Unbounded, that turned one
    bad night into a 444 KB report — 6,000 lines of the same codex token error —
    which then exceeded Slack's 40,000-char limit, so the alert about the
    failure could not be delivered. The alert failed because the failure was big.
    """

    def test_short_stderr_is_untouched(self):
        from memsync.llm import _stderr_excerpt
        assert _stderr_excerpt("token expired") == "token expired"

    def test_long_stderr_is_bounded(self):
        from memsync.llm import _stderr_excerpt
        out = _stderr_excerpt("x" * 50_000)
        assert len(out) < 1_000

    def test_keeps_the_tail_where_the_real_error_usually_is(self):
        from memsync.llm import _stderr_excerpt
        noisy = "warning: retrying\n" * 4_000 + "ERROR: could not refresh token"
        out = _stderr_excerpt(noisy)
        assert "ERROR: could not refresh token" in out
        assert "warning: retrying" in out
        assert "omitted" in out


class TestCodexBackend:
    def test_codex_exec_reads_prompt_from_stdin(self):
        config = Config()
        captured: dict = {}

        class Result:
            returncode = 0
            stdout = b"ok"
            stderr = b""

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["input"] = kwargs.get("input")
            captured["kwargs"] = kwargs
            return Result()

        with patch("memsync.llm.sys.platform", "win32"):
            with patch("memsync.llm._resolve_cli_path", return_value="C:/Users/test/AppData/Roaming/npm/codex.cmd"):
                with patch("memsync.llm.subprocess.run", side_effect=fake_run):
                    result = _call_codex("SYSTEM", "USER", "", config)

        assert captured["cmd"][0:3] == ["cmd.exe", "/c", "C:/Users/test/AppData/Roaming/npm/codex.cmd"]
        assert "exec" in captured["cmd"]
        assert captured["cmd"][-1] == "-"
        assert captured["input"] == b"SYSTEM\n\nUSER"
        assert result["text"] == "ok"
        # Scheduled cycles run detached, so the child CLI must not flash a window.
        assert "creationflags" in captured["kwargs"]

    def test_ephemeral_flag_is_passed(self):
        """
        memsync's own codex calls must not leave a rollout in ~/.codex/sessions.
        The Codex harvest sweeps that directory as user work, so without --ephemeral
        memsync's prompts would be ingested back into memory as if the user wrote
        them (self-ingestion). The fake path never launches a real process:
        subprocess.run is mocked, and if the mock were bypassed the nonexistent
        binary would fail the call instead of running codex.
        """
        captured: dict = {}

        class Result:
            returncode = 0
            stdout = b"ok"
            stderr = b""

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return Result()

        fake_path = "/nonexistent/fake-codex-for-test"
        with patch("memsync.llm._resolve_cli_path", return_value=fake_path):
            with patch("memsync.llm.subprocess.run", side_effect=fake_run) as mocked_run:
                _call_codex("SYSTEM", "USER", "", Config())

        assert mocked_run.call_count == 1
        assert "cmd" in captured
        assert "--ephemeral" in captured["cmd"]


class TestNoWindowKwargs:
    def test_windows_suppresses_console_window(self):
        with patch("memsync.llm.sys.platform", "win32"):
            kwargs = no_window_kwargs()
        assert "creationflags" in kwargs

    def test_non_windows_is_noop(self):
        with patch("memsync.llm.sys.platform", "linux"):
            assert no_window_kwargs() == {}


class TestOllamaBackend:
    def test_ollama_chat_disables_openai_retries(self):
        captured: dict = {}

        class ChatCompletions:
            @staticmethod
            def create(**kwargs):
                captured["chat_kwargs"] = kwargs
                choice = SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
                usage = SimpleNamespace(prompt_tokens=1, completion_tokens=1)
                return SimpleNamespace(choices=[choice], usage=usage)

        class OpenAI:
            def __init__(self, **kwargs):
                captured["client_kwargs"] = kwargs
                self.chat = SimpleNamespace(completions=ChatCompletions())

        fake_openai = SimpleNamespace(OpenAI=OpenAI)

        with patch.dict(sys.modules, {"openai": fake_openai}):
            with patch("memsync.llm._check_ollama_reachable"):
                result = _call_ollama("SYSTEM", "USER", "", Config())

        assert captured["client_kwargs"]["max_retries"] == 0


class TestGeminiBackend:
    def test_gemini_api_key_is_sent_in_header_not_url(self):
        captured: dict = {}

        class Response:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "ok"}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 1,
                        "candidatesTokenCount": 1,
                    },
                }

        def fake_post(url, **kwargs):
            captured["url"] = url
            captured["headers"] = kwargs["headers"]
            return Response()

        fake_httpx = SimpleNamespace(post=fake_post)
        config = Config(gemini_api_key="secret-key")

        with patch.dict(sys.modules, {"httpx": fake_httpx}):
            result = _call_gemini("SYSTEM", "USER", "", config)

        assert "secret-key" not in captured["url"]
        assert captured["headers"]["x-goog-api-key"] == "secret-key"
        assert result["text"] == "ok"
        assert result["text"] == "ok"

    def test_ollama_warmup_disables_openai_retries(self):
        captured: dict = {}

        class ChatCompletions:
            @staticmethod
            def create(**kwargs):
                captured["chat_kwargs"] = kwargs
                return SimpleNamespace()

        class OpenAI:
            def __init__(self, **kwargs):
                captured["client_kwargs"] = kwargs
                self.chat = SimpleNamespace(completions=ChatCompletions())

        fake_openai = SimpleNamespace(OpenAI=OpenAI)

        with patch.dict(sys.modules, {"openai": fake_openai}):
            _warmup_ollama_model(Config())

        assert captured["client_kwargs"]["max_retries"] == 0
