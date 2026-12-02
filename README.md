# memsync

[![GitHub stars](https://img.shields.io/github/stars/ianmiell/memsync?style=social)](https://github.com/ianmiell/memsync/stargazers)
[![GitHub forks](https://img.shields.io/github/forks/ianmiell/memsync?style=social)](https://github.com/ianmiell/memsync/network/members)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Cross-platform global memory manager for Claude Code, Codex, and similar AI coding agents.

Claude Code has no memory between sessions. memsync fixes that: it maintains one canonical `GLOBAL_MEMORY.md` in your cloud sync folder, then syncs it into each agent's startup instruction file such as `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`.

You can update memory manually with a single command, or install the daemon and let it run in the background — harvesting your session transcripts every night and keeping your memory current without any intervention.

These memory management principles apply broadly, so memsync's core functionality should work across various AI coding agents.

---

## How it works

```
OneDrive/.claude-memory/
  GLOBAL_MEMORY.md          ← source of truth, synced across all machines
  backups/                  ← automatic backups before every write
  sessions/                 ← raw session notes, append-only audit trail
  harvested.json            ← index of Claude Code sessions already harvested
  usage.jsonl               ← API usage log, synced across machines

~/.claude/CLAUDE.md         ← symlink → GLOBAL_MEMORY.md (Mac/Linux)
                               copy of GLOBAL_MEMORY.md (Windows)

~/.claude/projects/<key>/   ← Claude Code session transcripts (machine-local)
  <uuid>.jsonl

docs/examples/              ← example CLAUDE.md files for different product types
  CLAUDE.md.b2b_saas
  CLAUDE.md.consumer_app
  CLAUDE.md.api_platform
```

Claude Code reads `~/.claude/CLAUDE.md`, and Codex reads `~/.codex/AGENTS.md` (or `$CODEX_HOME/AGENTS.md`). memsync keeps those instruction targets current from the same source of truth. Other tools also write to the Codex file, so memsync owns only a block between `<!-- BEGIN memsync` and `<!-- END memsync -->` there and leaves the rest of the file alone. See `docs/examples/` for example `CLAUDE.md` files tailored to different product types. Agents that cannot load the memsync skill, Codex included, can run `memsync context "<task>"` before non-trivial work to pull in the relevant memory.

Memory is updated two ways:
- **`memsync harvest`** — reads Claude Code's session transcript directly and extracts what's worth remembering. No notes required from you.
- **`memsync refresh --notes "..."`** — you tell it what to remember. Use this for deliberate captures or non-Claude-Code work.

---

## Requirements

- Python 3.11+
- At least one model backend you already have access to. No API key or per-token billing is needed:
  - **Claude Code** (`claude` CLI, signed in with a Pro or Max subscription). This is the default.
  - **Gemini CLI** (`gemini`, signed in with your Google account). Used if Claude Code is unavailable.
  - **Ollama** running locally. Last-resort fallback.
- One of: OneDrive, iCloud Drive, Google Drive, or any folder you specify

memsync runs your existing CLI tools as subprocesses, so it uses the subscriptions you already pay for. See [Model backends](#model-backends) to change the order.

---

## Installation

```bash
pip install memsync
```

---

## Quick start

```bash
# 1. Initialize (auto-detects your cloud provider)
memsync init

# 2. Check that a model backend is ready (claude CLI signed in, etc.)
memsync doctor

# 3. Edit your memory file — fill in who you are, active projects, preferences
# File is at: OneDrive/.claude-memory/GLOBAL_MEMORY.md

# 4. After a Claude Code session, let memsync read the transcript automatically
memsync harvest

# Or tell it explicitly what to remember
memsync refresh --notes "Decided to use JWT tokens instead of sessions."

# 5. Verify everything is wired up
memsync status
memsync doctor
```

> **Recommended: run the daemon.** The steps above work fine manually, but most users install the daemon so memory updates happen automatically every night — no commands needed after setup. See [Automation with the daemon](#automation-with-the-daemon).

---

## Commands

| Command | Description |
|---|---|
| `memsync init` | First-time setup: create directory structure, sync instruction targets |
| `memsync harvest` | Extract memories from a Claude Code session transcript |
| `memsync refresh --notes "..."` | Merge explicit notes into memory |
| `memsync usage` | Show model calls, token counts and backend timings across all machines |
| `memsync show` | Print current GLOBAL_MEMORY.md |
| `memsync context "<task>"` | Show the memory sections most relevant to a task, with no model call |
| `memsync diff` | Diff current memory vs last backup |
| `memsync status` | Show paths, provider, sync state |
| `memsync stale` | List hot-layer entries unchanged for a long time (report only) |
| `memsync doctor` | Self-check: verify installation health without API calls |
| `memsync providers` | List all providers and detection status |
| `memsync config show` | Print current config |
| `memsync config set <key> <value>` | Update a config value |
| `memsync prune` | Remove old backups |

### `memsync context`

Looks up the memory sections that matter for a task. It ranks sections of `GLOBAL_MEMORY.md` and `MEMORY_ARCHIVE.md` with BM25 keyword scoring, so it makes no model call, needs no network, and costs nothing. The hard constraints and the memory index are skipped because they are already loaded in every session. Hot-layer sections get a small boost over archive sections. The command only reads; it never commits, pulls or pushes the store.

```bash
memsync context "fix the Widget Factory deploy script"
memsync context "release checklist" --limit 3 --max-chars 400
memsync context "release checklist" --json      # JSON only on stdout
memsync context "release checklist" --no-archive
```

Exit code 0 with an empty result when nothing matches, and 2 when the memory directory or `GLOBAL_MEMORY.md` is missing.

### `memsync stale`

Lists bullets in `GLOBAL_MEMORY.md` that have not changed in a long time, so you can confirm or prune them. It only reports. It never edits a file, commits, or pushes, and it makes no network or LLM calls.

```bash
memsync stale               # entries unchanged for stale_days or more (default 90)
memsync stale --days 180    # use a different threshold
memsync stale --json        # JSON only on stdout: threshold_days, stale, undated, checked
```

Entries under `## Hard constraints` and `## Memory index` are never reported. Each entry's age comes from `git blame` on `GLOBAL_MEMORY.md` when the store is a git work tree (lines not yet committed count as changed today). Otherwise the latest `YYYY-MM-DD` date written in the bullet is used. Entries with neither are listed as undated, never guessed. The source is shown next to each age. Set the default threshold with `memsync config set stale_days 120`. `memsync doctor` prints a count as an informational line that never changes its exit code. The command exits 0 whether or not anything is stale, and 2 if the memory file cannot be found.

### `memsync harvest` options

```bash
memsync harvest                        # prompt to confirm, then harvest latest session
memsync harvest --all                  # sweep all projects (for nightly scheduled runs)
memsync harvest --dry-run              # preview what would change, no write
memsync harvest --auto                 # skip prompt, silent (for daemon/hook use)
memsync harvest --force                # re-harvest even if already processed
memsync harvest --session path/to.jsonl  # harvest a specific session file
memsync harvest --project ~/.claude/projects/<key>  # harvest from a specific project dir
```

### `memsync refresh` options

```bash
memsync refresh --notes "inline notes"
memsync refresh --file notes.txt
echo "notes" | memsync refresh
memsync refresh --notes "..." --dry-run      # preview changes, no write
```

### `memsync init` options

```bash
memsync init                          # auto-detect provider
memsync init --provider icloud        # use a specific provider
memsync init --sync-root /path/to/folder  # use a custom path
memsync init --force                  # reinitialize even if already set up
```

### `memsync config set` keys

```bash
memsync config set llm_backend gemini_cli         # make this backend first in the chain
memsync config set provider icloud
memsync config set sync_root /path/to/custom/folder
memsync config set keep_days 60
memsync config set max_memory_lines 300
memsync config set claude_md_target ~/.claude/CLAUDE.md
memsync config set codex_agents_target ~/.codex/AGENTS.md
```

### `memsync usage`

Tracks every model call made by memsync across all machines. The log is stored in your cloud sync folder so it accumulates across devices.

```
All time:
  Calls:           42
  Input tokens:    310,402
  Output tokens:   18,204
  Estimated cost:  $1.2045

This month (2026-03):
  Calls:           12
  ...

By machine:
  macbook-pro           28 call(s)  $0.8210
  desktop-win           14 call(s)  $0.3835

Recent (last 10):
  2026-03-21 14:02  harvest    4821 in /   312 out  $0.0192  [macbook-pro] changed
```

The cost figures are what the same tokens would cost at public API rates. They are a size gauge, not a bill: with the default subscription backends you are not charged per token.

---

## Automation with the daemon

The recommended way to use memsync is to install the daemon and forget about it. Every night it reads your Claude Code session transcripts and automatically extracts what's worth keeping — no commands, no notes, no maintenance.

```bash
pip install 'memsync[daemon]'    # note: quotes required on Mac/zsh
memsync daemon start --detach    # start in background now
memsync daemon install           # register as a system service (auto-starts on boot)
```

What runs automatically:

| Job | Schedule | What it does |
|---|---|---|
| Harvest | 2:00am | Reads session transcripts, extracts memories |
| Refresh | 11:55pm | Merges notes captured via mobile endpoint |
| Drift check | Every 6h | Alerts if any instruction target is out of sync |
| Backup mirror | Hourly | Local copy of `.claude-memory/` (opt-in) |
| Email digest | Monday 9am | Weekly summary of memory changes (opt-in) |

The daemon also runs:
- A **web UI** (port 5000) for viewing and editing `GLOBAL_MEMORY.md` in a browser
- A **mobile capture endpoint** (port 5001) for sending notes from iPhone Shortcuts or any HTTP client

### Daemon commands

```bash
memsync daemon start             # start in foreground (Ctrl+C to stop)
memsync daemon start --detach    # start as a background process
memsync daemon stop              # stop the background daemon
memsync daemon status            # show running status and job config
memsync daemon schedule          # show all scheduled jobs and next run times
memsync daemon install           # register as a system service (auto-starts on boot)
memsync daemon uninstall         # remove system service registration
memsync daemon web               # open the web UI in your browser
```

For platform-specific auto-start setup, see [`docs/DAEMON_SETUP.md`](docs/DAEMON_SETUP.md):
- **Mac** — launchd (auto-start at login)
- **Windows** — Task Scheduler (auto-start at login)
- **Linux** — systemd (auto-start at boot)
- **Raspberry Pi** — full 24/7 setup guide

---

## Claude Integration Enhancements

`memsync` now supports advanced integrations with external tools, such as Slack bots, to provide Claude with enhanced memory and context.

-   **Conversation Continuity**: When integrating Claude into conversational platforms (e.g., Slack threads), `memsync` can now manage Claude's session history. This allows Claude to remember previous turns in a conversation, providing a more continuous and coherent interaction experience.
-   **Project Context (`PROJECT_CWD`)**: You can configure a specific project working directory (`PROJECT_CWD`) for Claude. When Claude is invoked from an integrated tool, it will operate within the context of this specified directory. This ensures Claude has access to relevant project files, synced instruction files such as `CLAUDE.md` or `AGENTS.md`, and Git context, enabling it to provide more accurate and context-aware responses.

For detailed setup and configuration of these enhancements, please refer to [`CONFIG.md`](CONFIG.md) for `PROJECT_CWD` settings and [`docs/getting-started.md`](docs/getting-started.md) for integration examples.

---

## Cloud providers

| Provider | macOS | Windows | Linux |
|---|---|---|---|
| OneDrive | ✓ | ✓ | ✓ (rclone) |
| iCloud Drive | ✓ | ✓ | ✗ |
| Google Drive | ✓ | ✓ | ✓ (rclone) |
| Custom path | ✓ | ✓ | ✓ |

Detection is automatic. If multiple providers are found during `memsync init`, you'll be prompted to choose.

**Windows note:** Symlinks require admin rights or Developer Mode on Windows. memsync copies `GLOBAL_MEMORY.md` into instruction targets such as `~/.claude/CLAUDE.md` instead of symlinking when needed.

**iCloud note:** iCloud Drive doesn't sync dot-folders on Mac. memsync stores data in `claude-memory/` (no leading dot) when using the iCloud provider.

---

## Configuration

Config file location:
- macOS/Linux: `~/.config/memsync/config.toml`
- Windows: `%APPDATA%\memsync\config.toml`

Config is machine-specific — two machines can use different providers pointing to the same cloud storage location.

Example config:

```toml
[core]
provider = "onedrive"
max_memory_lines = 400

[paths]
claude_md_target = "/Users/you/.claude/CLAUDE.md"
codex_agents_target = "/Users/you/.codex/AGENTS.md"

[backups]
keep_days = 30

[llm]
backends = ["claude_code", "gemini_cli", "ollama"]
claude_code_model = "haiku"
gemini_model = "gemini-2.5-flash"
ollama_model = "llama3.2:3b"
```

### Model backends

memsync tries each backend in `[llm] backends` in order and uses the first one that answers.

| Backend | What it runs | Billing |
|---|---|---|
| `claude_code` | `claude -p` (Claude Code CLI) | Your Pro/Max subscription |
| `codex` | `codex exec` (Codex CLI) | Your ChatGPT subscription |
| `gemini_cli` | `gemini` (Gemini CLI) | Your Google account's free or paid tier |
| `ollama` | A local Ollama model | Free, runs on your machine |
| `gemini` | Gemini REST API | Metered if you use an AI Studio key |
| `anthropic` | Anthropic REST API | Metered, pay per token |

The last two are optional and never used unless you add them to `backends` yourself. If you do, keep their keys in `config.toml` (machine-local, never in the synced folder) and track spend with `memsync usage`.

`memsync doctor` reports which backends in your chain are ready.

---

## What belongs in GLOBAL_MEMORY.md

The memory file is your **identity layer** — not a knowledge base, not project docs.

Good things to include:
- Who you are, your roles, active projects
- Current priorities and focus
- Standing preferences (communication style, output format)
- Hard constraints (rules that must never be softened through compaction)

See `docs/global-memory-guide.md` for a complete guide.

---

## Known limitations

- **Concurrent writes:** Running `memsync refresh` or `memsync harvest` on two machines simultaneously results in the last write winning. The losing write's backup is in `backups/`. Risk is low since writes are infrequent.
- **Max memory size:** The memory file is kept under ~400 lines. Very dense files may hit the 4096 token response limit — reduce the file size if you see truncation errors.
- **Harvest reads local sessions only:** `~/.claude/projects/` is machine-local and not synced. The nightly harvest job runs on whichever machine has the session files. On machines without Claude Code (e.g. a Pi), the harvest job skips silently.
- **Subscription rate limits:** the default backends share your Claude Code and Gemini CLI usage limits. A large overnight harvest counts against the same quota as your interactive sessions; memsync falls through to the next backend if one is rate-limited.

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). To add a new cloud provider, see [docs/adding-a-provider.md](docs/adding-a-provider.md).

---

## License

MIT
