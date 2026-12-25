---
name: remote-claude-dispatcher
description: Headless multi-project dispatcher and rsync code-sync tool for running Claude Code on an isolated remote Linux server/VPS over SSH without popping up local terminal windows. Use when delegating coding, auditing, or refactoring tasks to a remote Claude Code instance while keeping per-project directory isolation, zero session cross-talk, and safe local code synchronization.
---

# Remote Claude Dispatcher (`remote-claude-dispatcher`)

Dispatch tasks silently from any local AI Agent to a **Claude Code CLI** installed on a dedicated remote Linux host/VPS over key-based SSH — with **zero local terminal pop-ups**, **strict per-project directory isolation**, **session anti-crosstalk**, and **safe incremental `rsync` code sync**.

## When to Use

- The user asks to delegate coding, architecture review, or refactoring to a remote Claude Code instance (e.g. "let Opus handle this", "dispatch to remote Claude").
- You want to keep Claude Code isolated on a clean remote Linux host while syncing only clean source code back to the local workstation for runtime testing.
- Multiple local conversations need to dispatch tasks to the same remote host without mixing project directories or conversation contexts.

## Core Design & Safety Rules

1. **Zero Hardcoded Secrets & Strict Local File Protection**:
   - Never store host IPs, SSH ports, usernames, keys, or passwords inside the skill or repo.
   - All connection settings live exclusively in the user's local `~/.config/remote-claude/config.env`. `rcd.py` refuses symlinks and non-regular files on all platforms, and enforces current-user ownership + `0600` permissions on macOS/Linux (on native Windows, protect the user profile directory via Windows ACL).
   - **Development & Test Environment**: Developed and verified on **macOS (Apple Silicon arm64)** dispatching to a dedicated **remote Linux host**; supports macOS, Linux, Windows WSL2 (full), and native Windows (`init / doctor / projects / run`; `sync` requires `rsync` or WSL2).
2. **Non-Root Remote Execution & Hardened SSH**:
   - `RCD_REMOTE_USER` cannot be `root`, and remote commands verify `id -u != 0`.
   - SSH enforces `BatchMode=yes`, `ForwardAgent=no`, `ForwardX11=no`, `ClearAllForwardings=yes`, `PreferredAuthentications=publickey`, `RequestTTY=no`, and `StrictHostKeyChecking=yes` by default.
   - Prompts are transmitted over **SSH stdin** (never in argv), preventing `ps` exposure and argv length limits.
3. **Per-Project Directory Isolation**:
   - Permanent projects map to `${RCD_REMOTE_PROJECTS_ROOT}/<project_name>` (or an explicit entry in `RCD_PROJECT_OVERRIDES`).
   - Ad-hoc one-off tasks map to a unique `${RCD_REMOTE_SCRATCH_ROOT}/<YYYYMMDD-HHMMSS-rand>-<task_name>` via `--scratch`.
   - Project names (`^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$`) and remote paths (`^/[a-zA-Z0-9_./-]+$`) are strictly allowlisted.
4. **Zero Session Cross-Talk**:
   - Every `run` starts a **fresh isolated session** (`claude -p`) by default.
   - `--resume <session_id>` is validated against local `history.jsonl` and **refuses cross-project resume**. For `--scratch`, resuming automatically reuses the recorded scratch directory.
5. **Safe `rsync` Code Sync**:
   - Transfers only regular files and directories (`-rtvz --no-perms --no-owner --no-group --no-links --no-devices --no-specials`).
   - Built-in exclusions protect `data/`, `*.db*`, `*.sqlite*`, `.env*`, `*.local.json`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `.git`, `__pycache__/`, `node_modules/`, and `.DS_Store`. User `--exclude` patterns cannot clear built-in rules.
   - `--dry-run` performs a real non-writing rsync preview without creating the local directory. Real `--delete` requires `--confirm-delete` and enforces `--max-delete` (default `50`).
6. **Explicit User Authorization & Account Compliance Guardrails**:
   - **Human-Triggered Single Runs Only**: Dispatch `run` ONLY when explicitly requested by the user (confirm before billable/quota-consuming `run`, `sync --direction push`, or `--delete`). **NEVER** schedule `rcd.py run` inside `cron`, background watchdogs, or infinite auto-retry loops.
   - **Local Serial Execution Lock (`run.lock`)**: `rcd.py run` acquires a fail-closed exclusive local kernel lock (`~/.config/remote-claude/run.lock`, `O_NOFOLLOW`; exact mode `0600` + `fcntl.flock` on macOS/Linux, `msvcrt.locking` on native Windows). This prevents concurrent `run` invocations sharing the same local lock file (returning `concurrent_run_blocked`); it does not enforce cross-machine locking or a frequency rate limit, and if an SSH call times out the local lock is released while the remote process state remains unknown.
   - **Official Unmodified CLI & Billing Policy**: Only invoke Anthropic's unmodified `claude -p` binary; never extract, relay, or spoof OAuth tokens. For heavy automation, CI/CD, or team workflows, configure a pay-per-token `ANTHROPIC_API_KEY` (or AWS Bedrock / Google Vertex AI) on the remote host in compliance with Anthropic's Terms of Service.
   - Never modify remote firewall, SSH daemon, or proxy/network configurations.

## Quick Setup (One-Time)

```bash
python3 scripts/rcd.py init
# Edit ~/.config/remote-claude/config.env with your own VPS SSH details
python3 scripts/rcd.py doctor
```

## Standard Workflow

1. **Check Existing Remote Projects** (read-only, avoids duplicate folders):
   ```bash
   python3 scripts/rcd.py projects
   ```
2. **Dispatch a Task (Dry-Run First if Unsure)**:
   ```bash
   python3 scripts/rcd.py run \
     --project my_app \
     --prompt "Implement the REST endpoint for item listing and add unit tests." \
     --dry-run
   ```
   Remove `--dry-run` to execute silently and return structured JSON (`ok`, `project`, `scratch`, `remote_dir`, `session_id`, `elapsed_sec`, `returncode`, `result`, `stderr`).
3. **Continue the Same Task (Optional)**:
   ```bash
   python3 scripts/rcd.py run \
     --project my_app \
     --resume <session_id> \
     --prompt "Fix the failing edge case in test_items.py."
   ```
4. **Preview & Sync Clean Source Code Back to Local Machine**:
   ```bash
   python3 scripts/rcd.py sync --project my_app --local /path/to/local/my_app --direction pull --dry-run
   python3 scripts/rcd.py sync --project my_app --local /path/to/local/my_app --direction pull
   ```

## Files in This Skill

- `scripts/rcd.py` — Zero-dependency Python 3 CLI (`init`, `doctor`, `projects`, `run`, `sync`).
- `scripts/test_rcd.py` — Offline unit & local `rsync` integration tests.
- `assets/config.env.example` — Sanitized configuration template.
- `references/security_checklist.md` — Operational safety and anti-crosstalk checklist.
- `LICENSE` — MIT License.
