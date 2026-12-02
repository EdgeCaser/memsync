"""
Guards for memsync's no-metered-API principle.

memsync runs on subscription CLIs (Claude Code, Gemini CLI) and local Ollama.
The metered REST backends exist for people who opt in, but nothing in the
defaults or the setup docs may steer a new user toward a paid API key. The
docs drifted once already: README told every user to get an Anthropic key
long after the code stopped needing one.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from memsync.config import DEFAULT_LLM_BACKENDS, Config
from memsync.daemon.service import render_systemd_unit

METERED_BACKENDS = {"anthropic", "gemini"}

REPO_ROOT = Path(__file__).resolve().parent.parent
USER_FACING_DOCS = [
    "README.md",
    "docs/getting-started.md",
    "docs/DAEMON_SETUP.md",
]
# Phrases that only appear when a doc tells the user to set up a paid key.
API_KEY_SETUP_PHRASES = [
    "sk-ant",
    "ANTHROPIC_API_KEY",
    "config set api_key",
    "console.anthropic.com",
]


def test_default_backends_are_not_metered():
    assert not METERED_BACKENDS & set(DEFAULT_LLM_BACKENDS)


def test_fresh_config_backends_are_not_metered():
    assert not METERED_BACKENDS & set(Config().llm_backends)


@pytest.mark.parametrize("doc", USER_FACING_DOCS)
def test_user_docs_do_not_ask_for_an_api_key(doc):
    path = REPO_ROOT / doc
    if not path.exists():
        pytest.skip(f"{doc} not present (installed package, not a checkout)")
    text = path.read_text(encoding="utf-8")
    found = [phrase for phrase in API_KEY_SETUP_PHRASES if phrase in text]
    assert not found, f"{doc} tells users to set up a metered API key: {found}"


class TestSystemdUnit:
    def test_runs_as_invoking_user(self):
        unit = render_systemd_unit("/usr/local/bin/memsync", "pi")
        assert "User=pi\n" in unit
        assert "ExecStart=/usr/local/bin/memsync daemon start" in unit

    @pytest.mark.parametrize("user", ["", "root"])
    def test_no_user_line_without_a_real_user(self, user):
        unit = render_systemd_unit("/usr/local/bin/memsync", user)
        assert "User=" not in unit

    def test_carries_no_api_key(self):
        unit = render_systemd_unit("/usr/local/bin/memsync", "pi")
        assert "API_KEY" not in unit
