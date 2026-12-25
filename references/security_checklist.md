# Security & Anti-Crosstalk Checklist

Before using `remote-claude-dispatcher` in production workflows, verify every item below:

1. **Config & History Isolation (`0600` Fail-Closed)**
   - Personal connection details live only in `~/.config/remote-claude/config.env` (never inside the skill folder).
   - `rcd.py` enforces non-symlink, current-user ownership, and `0600` permissions on both `config.env` and `history.jsonl`.
   - Passwordless SSH key auth is required (`BatchMode=yes`, `PreferredAuthentications=publickey`, `ForwardAgent=no`, `ForwardX11=no`, `ClearAllForwardings=yes`, `StrictHostKeyChecking=yes`).

2. **Non-Root Remote Execution**
   - Use a dedicated non-root user for both `RCD_SSH_USER` and `RCD_REMOTE_USER` whenever possible.
   - `RCD_REMOTE_USER` cannot be `root`, and remote commands verify `id -u != 0`.

3. **Per-Project & Local Workspace Boundaries**
   - Permanent projects live under `RCD_REMOTE_PROJECTS_ROOT/<project>` (or an explicit entry in `RCD_PROJECT_OVERRIDES`).
   - One-off experiments use `--scratch` so they go into a unique `RCD_REMOTE_SCRATCH_ROOT/<YYYYMMDD-HHMMSS-rand>-<name>`.
   - Set `RCD_LOCAL_WORKSPACE_ROOT` in `config.env` to restrict `sync --local` strictly to your designated local workspace directory.

4. **Session Isolation**
   - Default `run` creates a fresh session (`claude -p`, prompt via stdin).
   - `--resume <session_id>` is verified against `history.jsonl` and refuses cross-project resume.
   - Never pass `--dangerously-skip-permissions` automatically.

5. **Data & Secret Hygiene on Sync**
   - `sync` transfers only regular files and directories (`--no-links --no-devices --no-specials --no-perms --no-owner --no-group`).
   - Built-in exclusions protect `data/`, `*.db*`, `*.sqlite*`, `.env*`, `*.local.json`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `.git`, `__pycache__/`, `node_modules/`, and `.DS_Store`.
   - Always run `--dry-run` before your first `push` or `pull --delete`. Real `--delete` requires `--confirm-delete` and is capped by `--max-delete` (default `50`).

6. **Anthropic Terms & Account Safety Guardrails**
   - **Explicit User Authorization & Single Runs Only**: Always obtain explicit user confirmation before executing billable/quota-consuming `run`, `sync --direction push`, or `--delete`. Never place `rcd.py run` inside `cron`, background watchdogs, or automated retry loops.
   - **Local Serial Execution Lock (`run.lock`)**: `rcd.py run` enforces a fail-closed local exclusive kernel lock (`~/.config/remote-claude/run.lock`, exact mode `0600`, `O_NOFOLLOW`, `fcntl.flock`) across local callers sharing that lock file. Note that this lock does not rate-limit sequential calls, does not coordinate across different machines, and releases locally if SSH times out (remote state unknown).
   - **Official CLI & API Key for Automation**: Only invoke the official unmodified `claude -p` binary without extracting, relaying, or spoofing OAuth tokens. For heavy automation, CI/CD, or multi-user workflows, use a pay-per-token `ANTHROPIC_API_KEY` (or AWS Bedrock / Google Vertex AI) on the remote host rather than a personal consumer subscription.
