# Remote Claude Dispatcher

A lightweight, zero-dependency skill & CLI for silently dispatching coding tasks from any local AI Agent to a **Claude Code CLI** running on a dedicated remote Linux host/VPS over SSH — with **per-project directory isolation**, **zero session cross-talk**, and **safe incremental `rsync` sync**.

## Why This Exists

Running Claude Code on a clean, dedicated remote Linux host keeps your local workstation environment completely separated from remote agent execution. However, managing multiple projects manually over raw SSH terminals is error-prone:

- Multiple local conversations accidentally mix contexts in the same remote folder.
- Manually typing SSH commands and copying code back and forth slows down iteration.
- Unsanitized shell string concatenation risks quoting bugs or accidental pushes of local `.env`/database files.

`remote-claude-dispatcher` solves all three with a single audited Python 3 standard-library CLI (`scripts/rcd.py`).

## Features

- **Zero Local Terminal Pop-Ups**: Runs headlessly over hardened non-interactive SSH (`BatchMode=yes`, `ForwardAgent=no`, `ForwardX11=no`, `ClearAllForwardings=yes`, `RequestTTY=no`, `StrictHostKeyChecking=yes`).
- **Prompt via SSH Stdin**: Prompts never appear in remote argv or `ps`, and `--prompt-file` enforces regular-file and 256 KiB size checks.
- **Strict Project Routing**: Permanent projects map to `${RCD_REMOTE_PROJECTS_ROOT}/<project>`; ad-hoc tasks map to a unique `${RCD_REMOTE_SCRATCH_ROOT}/<YYYYMMDD-HHMMSS-rand>-<task>`.
- **Anti-Crosstalk Sessions**: Fresh session by default; `--resume <session_id>` is bound to `(host, port, remote_user, project)` in local `0600` `history.jsonl` and blocks cross-project resume.
- **Safe `rsync` Code Sync**: Transfers regular files/dirs only (no symlink/device/owner/perm spoofing), blocks broad/symlink local paths, protects `.env*`, DB/SQLite sidecars, private keys, and `.git`, provides real `--dry-run` previews, and guards `--delete` with `--confirm-delete` and `--max-delete`.
- **Local Serial Execution Lock (`run.lock`)**: Uses a fail-closed non-symlink kernel lock (`~/.config/remote-claude/run.lock`; exact `0600` + `fcntl.flock` on macOS/Linux, `msvcrt.locking` on native Windows) to block concurrent local `run` calls sharing the same lock file (does not rate-limit sequential runs or coordinate across machines, and releases locally on SSH timeout while remote process state remains unknown).
- **Fail-Closed Config Security**: Refuses symlinks and non-regular files on `config.env`, `history.jsonl`, and `run.lock` across all platforms, enforces strict `0600` + owner checks on macOS/Linux (native Windows relies on user profile ACL), and forbids running remote Claude as `root`.

## Requirements & OS Support

- **Development & Real-World Test Environment**: Developed and verified on **macOS (Apple Silicon arm64)** dispatching to a dedicated **remote Linux host**.
- **Local Control Machine**:
  - **macOS / Linux (Full Support)**: Python 3.9+, OpenSSH client (`ssh`) with pre-verified host key in `~/.ssh/known_hosts`, `rsync`.
  - **Windows 10/11 (WSL2 Recommended for Full Support)**: Run inside WSL2 (Ubuntu) for full `init / doctor / projects / run / sync` parity.
  - **Native Windows (PowerShell / CMD)**: Supported for `init / doctor / projects / run` using Windows built-in OpenSSH and `msvcrt.locking` for `run.lock`; `sync` requires `rsync` (install via MSYS2/cwRsync or use WSL2). Note: POSIX `0600` mode checks apply on macOS/Linux; on native Windows, ensure your user profile directory ACL restricts access to your Windows account.
- **Remote Linux Host**: OpenSSH server (key-based auth, dedicated non-root user recommended), `rsync`, and `claude` CLI installed under a non-root user.

## Quick Start

> **Authorization Notice**: When invoked by an AI Agent, the calling Agent is responsible for obtaining explicit user confirmation before executing quota-consuming `run` tasks or `sync --direction push` / `--delete`.

```bash
# 1. Generate local config template (~/.config/remote-claude/config.env, mode 0600)
python3 scripts/rcd.py init

# 2. Fill in your remote host, SSH port, and non-root user
nano ~/.config/remote-claude/config.env

# 3. Read-only check of local tools, config permissions, and SSH connectivity
python3 scripts/rcd.py doctor

# 4. List existing remote project directories (read-only)
python3 scripts/rcd.py projects

# 5. Dispatch a coding task silently
python3 scripts/rcd.py run --project demo_app --prompt "Create a FastAPI health endpoint with tests."

# 6. Preview and pull clean source code back to your local machine
python3 scripts/rcd.py sync --project demo_app --local ./demo_app --direction pull --dry-run
python3 scripts/rcd.py sync --project demo_app --local ./demo_app --direction pull
```

## Running Tests

```bash
python3 -m unittest discover -s scripts -p "test_*.py" -v
```

## Security & Compliance Notice

- Never commit `~/.config/remote-claude/config.env` or any private SSH key.
- **Usage Policy**: Only invoke Anthropic's official unmodified `claude -p` CLI — never extract, relay, or spoof OAuth tokens. Keep personal consumer subscription usage strictly human-triggered, serial (protected locally by `run.lock`), and low-frequency; never put `rcd.py run` inside `cron` or infinite retry loops. For heavy automation, CI/CD, or multi-user workflows, configure a pay-per-token `ANTHROPIC_API_KEY` (or AWS Bedrock / Google Vertex AI) on the remote host in compliance with Anthropic's Terms of Service.
- Review `references/security_checklist.md` before enabling automated workflows.

## License

MIT — see [LICENSE](LICENSE).
