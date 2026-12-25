#!/usr/bin/env python3
"""Remote Claude Dispatcher (rcd.py)

Zero-dependency CLI to dispatch headless Claude Code tasks to a remote Linux host
over SSH with per-project directory isolation, anti-crosstalk sessions, and safe rsync sync.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX fallback
    msvcrt = None

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "remote-claude"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.env"
DEFAULT_HISTORY_PATH = DEFAULT_CONFIG_DIR / "history.jsonl"
DEFAULT_LOCK_PATH = DEFAULT_CONFIG_DIR / "run.lock"
EXAMPLE_CONFIG_PATH = Path(__file__).resolve().parent.parent / "assets" / "config.env.example"

PROJECT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
SESSION_RE = re.compile(r"^[a-zA-Z0-9_-]{4,128}$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
DNS_HOST_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*$")
MODEL_RE = re.compile(r"^[a-zA-Z0-9._:/-]{1,80}$")
SAFE_REMOTE_PATH_RE = re.compile(r"^/[a-zA-Z0-9_./-]+$")
SAFE_EXCLUDE_RE = re.compile(r"^[a-zA-Z0-9_.*?/-]{1,128}$")
ASCII_INT_RE = re.compile(r"^[0-9]{1,6}$")

MAX_PROMPT_BYTES = 256 * 1024  # 256 KiB
MAX_OUTPUT_CHARS = 512 * 1024  # 512 KiB
DEFAULT_MAX_DELETE = 50
MAX_DELETE_LIMIT = 1000

FORBIDDEN_REMOTE_DIRS = frozenset({
    "/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64",
    "/media", "/mnt", "/opt", "/proc", "/root", "/run", "/sbin",
    "/srv", "/sys", "/tmp", "/usr", "/var",
})

FORBIDDEN_LOCAL_DIRS = frozenset({
    "/", "/Applications", "/Library", "/System", "/Users", "/Volumes",
    "/bin", "/dev", "/etc", "/home", "/opt", "/private", "/root",
    "/sbin", "/tmp", "/usr", "/var",
})

DEFAULT_RSYNC_EXCLUDES = [
    "data/",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.db-journal",
    "*.sqlite",
    "*.sqlite-wal",
    "*.sqlite-shm",
    "*.sqlite-journal",
    "*.sqlite3",
    "*.sqlite3-wal",
    "*.sqlite3-shm",
    ".env",
    ".env.*",
    "config.local.json",
    "*.local.json",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ed25519*",
    "__pycache__/",
    "*.pyc",
    ".pytest_cache/",
    ".git",
    ".git/",
    "node_modules/",
    ".DS_Store",
]


class ConfigError(ValueError):
    """Raised when configuration or user arguments fail validation."""


class RunLockError(RuntimeError):
    """Raised when another rcd.py run is already active on this machine."""

    def __init__(self, message: str, *, lock_path: str, holder: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.lock_path = lock_path
        self.holder = holder or {}


def resolve_config_path(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_val = os.environ.get("RCD_CONFIG", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return DEFAULT_CONFIG_PATH


def validate_project_name(name: str) -> str:
    if not name or not PROJECT_RE.fullmatch(name):
        raise ConfigError(
            f"Invalid project name {name!r}. Use 1-64 chars: letters, digits, '_' or '-', starting with alphanumeric."
        )
    return name


def validate_session_id(sid: str) -> str:
    if not sid or not SESSION_RE.fullmatch(sid):
        raise ConfigError(f"Invalid session_id {sid!r}.")
    return sid


def validate_host(host: str) -> str:
    if not host or host.startswith("-"):
        raise ConfigError("RCD_SSH_HOST must be a valid hostname or IP address.")
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    if len(host) <= 253 and DNS_HOST_RE.fullmatch(host):
        return host
    raise ConfigError(f"Invalid RCD_SSH_HOST: {host!r}")


def format_rsync_host(host: str) -> str:
    try:
        ip = ipaddress.ip_address(host)
        if ip.version == 6:
            return f"[{host}]"
    except ValueError:
        pass
    return host


def validate_ascii_int(val: str, field: str, lo: int, hi: int) -> int:
    if not ASCII_INT_RE.fullmatch(val):
        raise ConfigError(f"Invalid integer for {field}: {val!r}")
    num = int(val)
    if not (lo <= num <= hi):
        raise ConfigError(f"{field} must be between {lo} and {hi}, got {num}")
    return num


def validate_remote_abs_path(path_str: str, field: str, *, allow_root_parent: bool = False) -> str:
    if not path_str or not SAFE_REMOTE_PATH_RE.fullmatch(path_str):
        raise ConfigError(
            f"Invalid remote path for {field}: {path_str!r}. "
            "Must be an absolute POSIX path using only [a-zA-Z0-9_./-]."
        )
    parts = [p for p in path_str.split("/") if p]
    if ".." in parts or "." in parts or "//" in path_str:
        raise ConfigError(f"Path traversal or redundant slash not allowed for {field}: {path_str!r}")
    norm = "/" + "/".join(parts)
    if norm in FORBIDDEN_REMOTE_DIRS:
        raise ConfigError(f"Refusing broad/system remote path for {field}: {norm!r}")
    if not allow_root_parent and len(parts) < 2:
        raise ConfigError(f"Remote path for {field} must be at least 2 levels deep (e.g. /data/projects): {norm!r}")
    return norm


def validate_exclude_pattern(pat: str) -> str:
    if not pat or not SAFE_EXCLUDE_RE.fullmatch(pat) or pat.startswith(("!", "-", "+", ":", ".")):
        raise ConfigError(
            f"Invalid --exclude pattern {pat!r}. Must match [a-zA-Z0-9_.*?/-] and cannot start with control prefixes."
        )
    if ".." in pat.split("/"):
        raise ConfigError(f"Path traversal not allowed in --exclude pattern: {pat!r}")
    return pat


def check_private_file(path: Path, field: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise ConfigError(f"{field} not found: {path}. Run `python3 scripts/rcd.py init` first.") from exc
    except OSError as exc:
        raise ConfigError(f"Cannot inspect {field} ({path}): {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ConfigError(f"Refusing symlink for {field}: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"{field} must be a regular file: {path}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ConfigError(f"{field} must be owned by current user: {path}")
    if os.name != "nt":
        mode = stat.S_IMODE(st.st_mode)
        if (mode & 0o077) != 0:
            raise ConfigError(
                f"{field} permissions {oct(mode)} are too open. Run: chmod 600 {shlex.quote(str(path))}"
            )


def parse_env_file(path: Path) -> dict[str, str]:
    check_private_file(path, "Config file")
    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"Malformed line {lineno} in {path}: expected KEY=VALUE")
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        values[k] = v
    return values


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or resolve_config_path()
    raw = parse_env_file(path)

    host = validate_host(raw.get("RCD_SSH_HOST", "").strip())
    port = validate_ascii_int(raw.get("RCD_SSH_PORT", "22").strip(), "RCD_SSH_PORT", 1, 65535)

    ssh_user = raw.get("RCD_SSH_USER", "claude").strip()
    if not USER_RE.fullmatch(ssh_user):
        raise ConfigError(f"Invalid RCD_SSH_USER: {ssh_user!r}")

    remote_user = raw.get("RCD_REMOTE_USER", ssh_user).strip() or ssh_user
    if not USER_RE.fullmatch(remote_user):
        raise ConfigError(f"Invalid RCD_REMOTE_USER: {remote_user!r}")
    if remote_user == "root":
        raise ConfigError("RCD_REMOTE_USER cannot be 'root'. Configure a dedicated non-root remote user.")

    ssh_key = raw.get("RCD_SSH_KEY", "").strip()
    if ssh_key:
        if any(c in ssh_key for c in ("\n", "\0", "'", '"', " ", "\t")):
            raise ConfigError("RCD_SSH_KEY path cannot contain whitespace or quote characters.")
        ssh_key = str(Path(ssh_key).expanduser())

    strict_host_key = raw.get("RCD_SSH_STRICT_HOST_KEY", "yes").strip().lower() or "yes"
    if strict_host_key not in ("yes", "accept-new"):
        raise ConfigError("RCD_SSH_STRICT_HOST_KEY must be 'yes' or 'accept-new'.")

    claude_bin = validate_remote_abs_path(
        raw.get("RCD_CLAUDE_BIN", "/home/claude/.local/bin/claude").strip(),
        "RCD_CLAUDE_BIN",
    )
    projects_root = validate_remote_abs_path(
        raw.get("RCD_REMOTE_PROJECTS_ROOT", "/data/projects").strip(),
        "RCD_REMOTE_PROJECTS_ROOT",
    )
    scratch_root = validate_remote_abs_path(
        raw.get("RCD_REMOTE_SCRATCH_ROOT", "/data/scratch").strip(),
        "RCD_REMOTE_SCRATCH_ROOT",
    )

    local_workspace_root_raw = raw.get("RCD_LOCAL_WORKSPACE_ROOT", "").strip()
    local_workspace_root = ""
    if local_workspace_root_raw:
        lw = Path(local_workspace_root_raw).expanduser()
        if lw.is_symlink():
            raise ConfigError(f"RCD_LOCAL_WORKSPACE_ROOT cannot be a symlink: {lw}")
        local_workspace_root = str(lw.resolve())

    model = raw.get("RCD_DEFAULT_MODEL", "").strip()
    if model and not MODEL_RE.fullmatch(model):
        raise ConfigError(f"Invalid RCD_DEFAULT_MODEL: {model!r}")

    overrides_raw = raw.get("RCD_PROJECT_OVERRIDES", "{}").strip() or "{}"
    try:
        overrides = json.loads(overrides_raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in RCD_PROJECT_OVERRIDES: {exc}") from exc
    if not isinstance(overrides, dict):
        raise ConfigError("RCD_PROJECT_OVERRIDES must be a JSON object.")
    clean_overrides: dict[str, str] = {}
    for k, v in overrides.items():
        validate_project_name(str(k))
        clean_overrides[str(k)] = validate_remote_abs_path(str(v), f"RCD_PROJECT_OVERRIDES[{k}]")

    run_timeout = validate_ascii_int(raw.get("RCD_RUN_TIMEOUT", "600").strip(), "RCD_RUN_TIMEOUT", 10, 3600)

    return {
        "config_path": str(path),
        "host": host,
        "port": port,
        "ssh_user": ssh_user,
        "remote_user": remote_user,
        "ssh_key": ssh_key,
        "strict_host_key": strict_host_key,
        "claude_bin": claude_bin,
        "projects_root": projects_root,
        "scratch_root": scratch_root,
        "local_workspace_root": local_workspace_root,
        "default_model": model,
        "project_overrides": clean_overrides,
        "run_timeout": run_timeout,
    }


def resolve_remote_dir(
    cfg: dict[str, Any],
    project: str,
    *,
    scratch: bool = False,
    now: dt.datetime | None = None,
    nonce: str | None = None,
) -> str:
    validate_project_name(project)
    if scratch:
        ts = (now or dt.datetime.now()).strftime("%Y%m%d-%H%M%S")
        tag = nonce or secrets.token_hex(2)
        return f"{cfg['scratch_root']}/{ts}-{tag}-{project}"
    if project in cfg["project_overrides"]:
        return cfg["project_overrides"][project]
    return f"{cfg['projects_root']}/{project}"


def validate_local_sync_dir(cfg: dict[str, Any], local_arg: str, *, direction: str) -> Path:
    raw_path = Path(local_arg).expanduser()
    if raw_path.is_symlink():
        raise ConfigError(f"Refusing symlink as local sync target: {raw_path}")
    # Reject user symlinks along existing path components (ignoring macOS OS-level /var, /tmp, /etc links)
    os_root_links = {"/var", "/tmp", "/etc"}
    cur = Path("/") if raw_path.is_absolute() else Path.cwd()
    parts = raw_path.parts[1:] if raw_path.is_absolute() else raw_path.parts
    for part in parts:
        cur = cur / part
        if str(cur) not in os_root_links and cur.is_symlink():
            raise ConfigError(f"Refusing symlink in local sync path: {cur}")

    resolved = raw_path.resolve()
    home_resolved = Path.home().resolve()
    if str(resolved) in FORBIDDEN_LOCAL_DIRS or resolved == home_resolved:
        raise ConfigError(f"Refusing broad or home directory as local sync target: {resolved}")

    if cfg.get("local_workspace_root"):
        root = Path(cfg["local_workspace_root"]).resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ConfigError(
                f"Local sync path {resolved} is outside RCD_LOCAL_WORKSPACE_ROOT ({root})."
            ) from exc
        if resolved == root:
            raise ConfigError(f"Local sync path cannot be the workspace root itself: {root}")

    if direction == "push":
        if not resolved.exists() or not resolved.is_dir():
            raise ConfigError(f"Local directory does not exist for push: {resolved}")
    elif resolved.exists() and not resolved.is_dir():
        raise ConfigError(f"Local path exists and is not a directory: {resolved}")
    return resolved


def build_ssh_options(cfg: dict[str, Any]) -> list[str]:
    opts = [
        "-p", str(cfg["port"]),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "-o", f"StrictHostKeyChecking={cfg['strict_host_key']}",
        "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no",
        "-o", "ClearAllForwardings=yes",
        "-o", "PreferredAuthentications=publickey",
        "-o", "RequestTTY=no",
    ]
    if cfg["ssh_key"]:
        opts.extend(["-i", cfg["ssh_key"], "-o", "IdentitiesOnly=yes"])
    return opts


def build_ssh_base(cfg: dict[str, Any]) -> list[str]:
    return ["ssh"] + build_ssh_options(cfg) + [f"{cfg['ssh_user']}@{cfg['host']}"]


def wrap_remote_as_user(cfg: dict[str, Any], inner_shell_cmd: str) -> str:
    uid_guard = f'test "$(id -u)" -ne 0 || {{ echo "REFUSE_UID_0" >&2; exit 78; }}; {inner_shell_cmd}'
    if cfg["ssh_user"] == cfg["remote_user"]:
        return f"bash -lc {shlex.quote(uid_guard)}"
    return f"runuser -u {shlex.quote(cfg['remote_user'])} -- bash -lc {shlex.quote(uid_guard)}"


def build_remote_run_command(
    cfg: dict[str, Any],
    remote_dir: str,
    *,
    resume: str | None = None,
    model: str | None = None,
    output_format: str = "json",
) -> list[str]:
    # Prompt is passed via SSH stdin (never in argv) to avoid length limits and ps leaks.
    claude_args = [cfg["claude_bin"], "-p", "--output-format", output_format]
    use_model = model or cfg["default_model"]
    if use_model:
        if not MODEL_RE.fullmatch(use_model):
            raise ConfigError(f"Invalid model name: {use_model!r}")
        claude_args.extend(["--model", use_model])
    if resume:
        validate_session_id(resume)
        claude_args.extend(["--resume", resume])

    quoted_claude = " ".join(shlex.quote(a) for a in claude_args)
    qdir = shlex.quote(remote_dir)
    inner = (
        f"mkdir -p {qdir} && "
        f"test ! -L {qdir} && "
        f"cd {qdir} && "
        f"{quoted_claude}"
    )
    remote_cmd = wrap_remote_as_user(cfg, inner)
    return build_ssh_base(cfg) + [remote_cmd]


def detect_rsync_protect_args() -> bool:
    try:
        r = subprocess.run(["rsync", "--version"], text=True, capture_output=True, timeout=5)
        txt = (r.stdout + "\n" + r.stderr).lower()
        return "openrsync" not in txt and "protocol version 3" in txt
    except OSError:
        return False


def build_rsync_command(
    cfg: dict[str, Any],
    remote_dir: str,
    local_dir: Path,
    *,
    direction: str = "pull",
    delete: bool = False,
    max_delete: int = DEFAULT_MAX_DELETE,
    dry_run: bool = False,
    extra_excludes: list[str] | None = None,
    use_protect_args: bool | None = None,
    local_only_source: Path | None = None,
) -> list[str]:
    if direction not in ("pull", "push"):
        raise ConfigError(f"direction must be 'pull' or 'push', got {direction!r}")
    if not (1 <= max_delete <= MAX_DELETE_LIMIT):
        raise ConfigError(f"--max-delete must be 1..{MAX_DELETE_LIMIT}, got {max_delete}")

    validated_extras = [validate_exclude_pattern(p) for p in (extra_excludes or [])]

    # Safe sync flags: regular files & dirs with timestamps; no symlinks/devices/specials/uid/gid/perms spoofing
    cmd = [
        "rsync",
        "-rtvz",
        "--no-perms",
        "--no-owner",
        "--no-group",
        "--no-links",
        "--no-devices",
        "--no-specials",
        "--itemize-changes",
    ]
    protect = detect_rsync_protect_args() if use_protect_args is None else use_protect_args
    if protect:
        cmd.append("-s")
    if dry_run:
        cmd.append("--dry-run")
    if delete:
        cmd.extend(["--delete", f"--max-delete={max_delete}"])

    for pat in DEFAULT_RSYNC_EXCLUDES:
        cmd.extend(["--exclude", pat])
    for pat in validated_extras:
        cmd.extend(["--exclude", pat])

    local_spec = f"{str(local_dir.resolve()).rstrip('/')}/"
    if local_only_source is not None:
        src_spec = f"{str(local_only_source.resolve()).rstrip('/')}/"
        if direction == "pull":
            cmd.extend([src_spec, local_spec])
        else:
            cmd.extend([local_spec, src_spec])
        return cmd

    ssh_parts = ["ssh"] + build_ssh_options(cfg)
    cmd.extend(["-e", " ".join(ssh_parts)])

    rhost = format_rsync_host(cfg["host"])
    remote_spec = f"{cfg['ssh_user']}@{rhost}:{remote_dir.rstrip('/')}/"
    if direction == "pull":
        cmd.extend([remote_spec, local_spec])
    else:
        cmd.extend([local_spec, remote_spec])
    return cmd


def ensure_private_dir(path: Path) -> None:
    if path.is_symlink():
        raise ConfigError(f"Refusing symlink directory: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        os.chmod(path, 0o700)


@contextlib.contextmanager
def acquire_run_lock(project: str, lock_path: Path | None = None) -> Iterator[Path]:
    """Acquire a non-blocking exclusive local file lock to prevent concurrent runs."""
    target = lock_path or DEFAULT_LOCK_PATH
    ensure_private_dir(target.parent)
    if target.is_symlink():
        raise ConfigError(f"Refusing symlink lock file: {target}")

    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(target, flags, 0o600)
    except OSError as exc:
        raise ConfigError(f"Failed to open run lock file {target}: {exc}") from exc

    lock_backend = ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"Run lock path is not a regular file: {target}")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise ConfigError(f"Run lock file is not owned by current user: {target}")
        if os.name != "nt" and stat.S_IMODE(st.st_mode) != 0o600:
            raise ConfigError(f"Run lock file mode must be 0600 (got {oct(stat.S_IMODE(st.st_mode))}): {target}")

        if os.name == "nt":
            if msvcrt is None:
                raise ConfigError(
                    "Exclusive file locking (msvcrt.locking) is unavailable on this Windows Python build; "
                    "refusing to dispatch without serial lock protection."
                )
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                lock_backend = "msvcrt"
            except OSError as exc:
                raise RunLockError(
                    "Another remote Claude run is already in progress on this Windows machine. "
                    "Serial execution is enforced across local callers; wait for the active task to finish.",
                    lock_path=str(target),
                    holder={},
                ) from exc
        else:
            if fcntl is None:
                raise ConfigError(
                    "Exclusive file locking (fcntl.flock) is unavailable on this platform; "
                    "refusing to dispatch without serial lock protection."
                )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_backend = "fcntl"
            except BlockingIOError as exc:
                holder: dict[str, Any] = {}
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
                    if raw:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            holder = parsed
                except (OSError, json.JSONDecodeError):
                    holder = {}
                holder_desc = (
                    f"pid={holder.get('pid')}, project={holder.get('project')}, started_at={holder.get('started_at')}"
                    if holder
                    else "unknown holder"
                )
                raise RunLockError(
                    f"Another remote Claude run is already in progress ({holder_desc}). "
                    "Serial execution is enforced across local callers; wait for the active task to finish.",
                    lock_path=str(target),
                    holder=holder,
                ) from exc

        meta = {
            "pid": os.getpid(),
            "project": project,
            "started_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, (json.dumps(meta, ensure_ascii=False) + "\n").encode("utf-8"))
        os.fsync(fd)
        yield target
    finally:
        if lock_backend == "fcntl" and fcntl is not None:
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        elif lock_backend == "msvcrt" and msvcrt is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def read_history(history_path: Path | None = None) -> list[dict[str, Any]]:
    target = history_path or DEFAULT_HISTORY_PATH
    if not target.exists():
        return []
    check_private_file(target, "History file")
    entries: list[dict[str, Any]] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                entries.append(obj)
        except json.JSONDecodeError:
            continue
    return entries


def append_history(entry: dict[str, Any], history_path: Path | None = None) -> None:
    target = history_path or DEFAULT_HISTORY_PATH
    ensure_private_dir(target.parent)
    if target.is_symlink():
        raise ConfigError(f"Refusing symlink history file: {target}")
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(target, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"History path is not a regular file: {target}")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def lookup_session_binding(
    cfg: dict[str, Any],
    session_id: str,
    project: str,
    scratch: bool,
    history_path: Path | None = None,
) -> str | None:
    """Verify session_id belongs to the same (host, port, remote_user, project) and return its remote_dir if recorded."""
    entries = read_history(history_path)
    matched: dict[str, Any] | None = None
    for e in reversed(entries):
        if e.get("session_id") == session_id:
            matched = e
            break
    if matched is None:
        return None
    if (
        matched.get("host") != cfg["host"]
        or matched.get("port") != cfg["port"]
        or matched.get("remote_user") != cfg["remote_user"]
        or matched.get("project") != project
        or bool(matched.get("scratch", False)) != bool(scratch)
    ):
        raise ConfigError(
            f"Session {session_id!r} is bound to project {matched.get('project')!r} "
            f"({matched.get('remote_dir')!r}), refusing cross-project resume."
        )
    rec_dir = matched.get("remote_dir")
    if isinstance(rec_dir, str) and rec_dir:
        return validate_remote_abs_path(rec_dir, "recorded session remote_dir")
    return None


def read_prompt_input(prompt_arg: str | None, prompt_file: str | None) -> str:
    if prompt_file:
        p = Path(prompt_file).expanduser()
        try:
            st = os.lstat(p)
        except OSError as exc:
            raise ConfigError(f"Cannot inspect prompt file {p}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"Prompt file must be a regular non-symlink file: {p}")
        if st.st_size > MAX_PROMPT_BYTES:
            raise ConfigError(f"Prompt file exceeds {MAX_PROMPT_BYTES} bytes limit.")
        flags = os.O_RDONLY | (os.O_NOFOLLOW if hasattr(os, "O_NOFOLLOW") else 0)
        try:
            fd = os.open(p, flags)
            with os.fdopen(fd, "rb") as f:
                data = f.read(MAX_PROMPT_BYTES + 1)
        except OSError as exc:
            raise ConfigError(f"Cannot read prompt file {p}: {exc}") from exc
        if len(data) > MAX_PROMPT_BYTES:
            raise ConfigError(f"Prompt file exceeds {MAX_PROMPT_BYTES} bytes limit.")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ConfigError(f"Prompt file is not valid UTF-8: {exc}") from exc
    else:
        text = prompt_arg or ""
        if len(text.encode("utf-8")) > MAX_PROMPT_BYTES:
            raise ConfigError(f"Prompt exceeds {MAX_PROMPT_BYTES} bytes limit.")

    if "\x00" in text:
        raise ConfigError("Prompt cannot contain NUL bytes.")
    if not text.strip():
        raise ConfigError("Prompt cannot be empty.")
    return text


def truncate_text(s: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n...[truncated {len(s) - limit} chars]"


def cmd_init(args: argparse.Namespace) -> int:
    target = resolve_config_path(args.config)
    ensure_private_dir(target.parent)
    if target.is_symlink():
        raise ConfigError(f"Refusing to write to symlink config path: {target}")
    content = EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8")

    if not args.force:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(target, flags, 0o600)
        except FileExistsError:
            print(json.dumps({"ok": False, "error": f"Config already exists: {target}. Pass --force to overwrite."}, ensure_ascii=False))
            return 1
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
    else:
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".config.env.", dir=str(target.parent))
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(tmp_fd, 0o600)
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    print(json.dumps({"ok": True, "config_path": str(target), "mode": "0600"}, ensure_ascii=False))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    checks: dict[str, Any] = {
        "local_ssh": shutil.which("ssh") is not None,
        "local_rsync": shutil.which("rsync") is not None,
        "local_rsync_protect_args": detect_rsync_protect_args(),
    }
    try:
        cfg = load_config(resolve_config_path(args.config))
    except ConfigError as exc:
        print(json.dumps({"ok": False, "checks": checks, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    checks["config_mode_ok"] = True
    checks["remote_user_non_root"] = cfg["remote_user"] != "root"
    checks["ssh_user_non_root"] = cfg["ssh_user"] != "root"

    # Read-only probe: never mutates or creates remote directories
    probe = (
        f"echo SSH_OK; "
        f"test -x {shlex.quote(cfg['claude_bin'])} && echo CLAUDE_OK || echo CLAUDE_MISSING; "
        f"command -v rsync >/dev/null 2>&1 && echo RSYNC_OK || echo RSYNC_MISSING; "
        f"test -d {shlex.quote(cfg['projects_root'])} && echo PROJECTS_DIR_OK || echo PROJECTS_DIR_MISSING; "
        f"test -d {shlex.quote(cfg['scratch_root'])} && echo SCRATCH_DIR_OK || echo SCRATCH_DIR_MISSING"
    )
    ssh_cmd = build_ssh_base(cfg) + [wrap_remote_as_user(cfg, probe)]
    try:
        r = subprocess.run(ssh_cmd, text=True, capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        print(json.dumps({"ok": False, "checks": checks, "error_type": "timeout", "error": "SSH probe timed out after 20s"}, ensure_ascii=False, indent=2))
        return 1
    except OSError as exc:
        print(json.dumps({"ok": False, "checks": checks, "error_type": "os_error", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    out = r.stdout.strip().splitlines()
    checks["ssh_connected"] = "SSH_OK" in out
    checks["remote_claude_ok"] = "CLAUDE_OK" in out
    checks["remote_rsync_ok"] = "RSYNC_OK" in out
    checks["remote_projects_dir_exists"] = "PROJECTS_DIR_OK" in out
    checks["remote_scratch_dir_exists"] = "SCRATCH_DIR_OK" in out
    checks["sync_ready"] = bool(checks["local_rsync"] and checks["remote_rsync_ok"])
    required_keys = ["local_ssh", "config_mode_ok", "remote_user_non_root", "ssh_connected", "remote_claude_ok"]
    if os.name != "nt":
        required_keys.extend(["local_rsync", "remote_rsync_ok"])
    ok = all(checks[k] for k in required_keys)
    result: dict[str, Any] = {"ok": ok, "checks": checks}
    warnings: list[str] = []
    if os.name == "nt" and not checks["sync_ready"]:
        missing_side = []
        if not checks["local_rsync"]:
            missing_side.append("local Windows")
        if checks["ssh_connected"] and not checks["remote_rsync_ok"]:
            missing_side.append("remote host")
        if missing_side:
            warnings.append(f"rsync missing on {' and '.join(missing_side)}; sync is unavailable until rsync is installed (or use WSL2).")
    if cfg["ssh_user"] == "root":
        warnings.append("RCD_SSH_USER is 'root'. For least-privilege rsync, prefer a dedicated non-root SSH user.")
    if warnings:
        result["warning"] = " | ".join(warnings)
    if r.returncode != 0:
        result["stderr"] = truncate_text(r.stderr.strip(), 4096)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def cmd_projects(args: argparse.Namespace) -> int:
    cfg = load_config(resolve_config_path(args.config))
    qroot = shlex.quote(cfg["projects_root"])
    # Read-only listing: only real subdirectories, no mkdir side effects
    inner = (
        f"if [ -d {qroot} ]; then "
        f"for d in {qroot}/*; do "
        f"[ -d \"$d\" ] && [ ! -L \"$d\" ] && basename \"$d\" || true; "
        f"done; fi"
    )
    ssh_cmd = build_ssh_base(cfg) + [wrap_remote_as_user(cfg, inner)]
    try:
        r = subprocess.run(ssh_cmd, text=True, capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        print(json.dumps({"ok": False, "error_type": "timeout", "error": "SSH projects listing timed out"}, ensure_ascii=False))
        return 1
    except OSError as exc:
        print(json.dumps({"ok": False, "error_type": "os_error", "error": str(exc)}, ensure_ascii=False))
        return 1

    if r.returncode != 0:
        print(json.dumps({"ok": False, "returncode": r.returncode, "error": truncate_text(r.stderr.strip(), 4096)}, ensure_ascii=False))
        return 1
    names = sorted(x.strip() for x in r.stdout.splitlines() if PROJECT_RE.fullmatch(x.strip()))
    print(json.dumps({
        "ok": True,
        "projects_root": cfg["projects_root"],
        "projects": names,
        "overrides": cfg["project_overrides"],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(resolve_config_path(args.config))
    validate_project_name(args.project)
    if args.resume:
        validate_session_id(args.resume)

    timeout = cfg["run_timeout"]
    if args.timeout is not None:
        if not (10 <= args.timeout <= 3600):
            raise ConfigError(f"--timeout must be between 10 and 3600 seconds, got {args.timeout}")
        timeout = args.timeout

    prompt = read_prompt_input(args.prompt, args.prompt_file)

    recorded_dir = None
    if args.resume:
        recorded_dir = lookup_session_binding(cfg, args.resume, args.project, bool(args.scratch))

    remote_dir = recorded_dir or resolve_remote_dir(cfg, args.project, scratch=bool(args.scratch))

    cmd = build_remote_run_command(
        cfg,
        remote_dir,
        resume=args.resume,
        model=args.model,
        output_format="json",
    )
    if args.dry_run:
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
        print(json.dumps({
            "ok": True,
            "dry_run": True,
            "project": args.project,
            "scratch": bool(args.scratch),
            "remote_dir": remote_dir,
            "model": args.model or cfg["default_model"] or "(remote default)",
            "resume": args.resume or "",
            "timeout_sec": timeout,
            "prompt_bytes": len(prompt.encode("utf-8")),
            "prompt_sha256_prefix": digest,
        }, ensure_ascii=False, indent=2))
        return 0

    with acquire_run_lock(args.project):
        t0 = time.time()
        try:
            r = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            print(json.dumps({
                "ok": False,
                "error_type": "timeout",
                "project": args.project,
                "remote_dir": remote_dir,
                "elapsed_sec": round(time.time() - t0, 2),
                "error": f"Remote run timed out after {timeout}s (remote process state unknown).",
            }, ensure_ascii=False, indent=2))
            return 124
        except OSError as exc:
            print(json.dumps({
                "ok": False,
                "error_type": "os_error",
                "project": args.project,
                "remote_dir": remote_dir,
                "error": str(exc),
            }, ensure_ascii=False, indent=2))
            return 1

        elapsed = round(time.time() - t0, 2)
        raw_out = truncate_text(r.stdout.strip())
        raw_err = truncate_text(r.stderr.strip(), 16384)

        parsed_output: Any = None
        parse_error = ""
        if raw_out:
            try:
                parsed_output = json.loads(raw_out)
            except json.JSONDecodeError as exc:
                parse_error = f"Invalid JSON from remote Claude: {exc}"

        ok = False
        error_type = ""
        session_id = ""
        result_text = ""

        if r.returncode != 0:
            error_type = "remote_exit_nonzero"
            result_text = parsed_output.get("result", raw_out) if isinstance(parsed_output, dict) else raw_out
        elif not isinstance(parsed_output, dict):
            error_type = "protocol_error"
            parse_error = parse_error or "Remote Claude returned non-object or empty JSON."
            result_text = raw_out
        elif parsed_output.get("is_error") is True:
            error_type = "claude_error"
            result_text = str(parsed_output.get("result", ""))
        elif "result" not in parsed_output:
            error_type = "protocol_error"
            parse_error = "Remote Claude JSON missing 'result' field."
            result_text = raw_out
        else:
            ok = True
            result_text = str(parsed_output.get("result", ""))

        if isinstance(parsed_output, dict):
            raw_sid = parsed_output.get("session_id")
            if isinstance(raw_sid, str) and SESSION_RE.fullmatch(raw_sid):
                session_id = raw_sid

        summary: dict[str, Any] = {
            "ok": ok,
            "project": args.project,
            "scratch": bool(args.scratch),
            "remote_dir": remote_dir,
            "session_id": session_id,
            "elapsed_sec": elapsed,
            "returncode": r.returncode,
            "result": result_text,
            "stderr": raw_err,
        }
        if error_type:
            summary["error_type"] = error_type
        if parse_error:
            summary["error"] = parse_error

        try:
            append_history({
                "ts": int(time.time()),
                "host": cfg["host"],
                "port": cfg["port"],
                "remote_user": cfg["remote_user"],
                "project": args.project,
                "scratch": bool(args.scratch),
                "remote_dir": remote_dir,
                "session_id": session_id,
                "ok": ok,
                "elapsed_sec": elapsed,
            })
        except OSError as exc:
            summary["history_warning"] = f"Failed to write local history log: {exc}"

        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if ok else 1


def parse_rsync_itemize(stdout: str) -> tuple[list[str], list[str]]:
    changed: list[str] = []
    deleted: list[str] = []
    for line in stdout.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("*deleting"):
            parts = s.split(None, 1)
            deleted.append(parts[1] if len(parts) > 1 else s)
        elif len(s) > 12 and s[11] == " " and s[0] in (">", "<", "c", "h", "."):
            changed.append(s[12:])
    return changed, deleted


def cmd_sync(args: argparse.Namespace) -> int:
    cfg = load_config(resolve_config_path(args.config))
    remote_dir = resolve_remote_dir(cfg, args.project, scratch=bool(args.scratch))
    local_dir = validate_local_sync_dir(cfg, args.local, direction=args.direction)

    if args.delete and not args.dry_run and not args.confirm_delete:
        raise ConfigError(
            "Refusing --delete without --confirm-delete. Run with --dry-run first, then pass --delete --confirm-delete."
        )

    temp_preview_dir: tempfile.TemporaryDirectory[str] | None = None
    effective_local = local_dir
    if args.direction == "pull":
        if args.dry_run:
            # Never create the user's local_dir during --dry-run
            if not local_dir.exists():
                temp_preview_dir = tempfile.TemporaryDirectory(prefix="rcd_preview_")
                effective_local = Path(temp_preview_dir.name)
        else:
            local_dir.mkdir(parents=True, exist_ok=True)

    try:
        cmd = build_rsync_command(
            cfg,
            remote_dir,
            effective_local,
            direction=args.direction,
            delete=bool(args.delete),
            max_delete=args.max_delete,
            dry_run=bool(args.dry_run),
            extra_excludes=args.exclude or [],
        )
        try:
            r = subprocess.run(cmd, text=True, capture_output=True, timeout=300)
        except subprocess.TimeoutExpired:
            print(json.dumps({
                "ok": False,
                "error_type": "timeout",
                "direction": args.direction,
                "remote_dir": remote_dir,
                "local_dir": str(local_dir),
                "error": "rsync timed out after 300s",
            }, ensure_ascii=False, indent=2))
            return 124
        except OSError as exc:
            print(json.dumps({
                "ok": False,
                "error_type": "os_error",
                "direction": args.direction,
                "remote_dir": remote_dir,
                "local_dir": str(local_dir),
                "error": str(exc),
            }, ensure_ascii=False, indent=2))
            return 1
    finally:
        if temp_preview_dir is not None:
            temp_preview_dir.cleanup()

    changed, deleted = parse_rsync_itemize(r.stdout)
    payload: dict[str, Any] = {
        "ok": r.returncode == 0,
        "dry_run": bool(args.dry_run),
        "direction": args.direction,
        "remote_dir": remote_dir,
        "local_dir": str(local_dir),
        "returncode": r.returncode,
        "changed_count": len(changed),
        "delete_count": len(deleted),
        "changed": changed[:200],
        "to_delete": deleted[:200],
        "stderr": truncate_text(r.stderr.strip(), 8192),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if r.returncode == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rcd.py", description="Remote Claude Dispatcher")
    p.add_argument("--config", help="Path to config.env (default: $RCD_CONFIG or ~/.config/remote-claude/config.env)")
    sub = p.add_subparsers(dest="command", required=True)

    s_init = sub.add_parser("init", help="Create ~/.config/remote-claude/config.env with 0600 permissions")
    s_init.add_argument("--force", action="store_true", help="Atomically overwrite existing config.env")
    s_init.set_defaults(func=cmd_init)

    s_doc = sub.add_parser("doctor", help="Read-only check of local tools, config permissions, and remote host readiness")
    s_doc.set_defaults(func=cmd_doctor)

    s_proj = sub.add_parser("projects", help="Read-only list of existing remote project directories")
    s_proj.set_defaults(func=cmd_projects)

    s_run = sub.add_parser("run", help="Dispatch a headless Claude Code prompt to an isolated remote folder")
    s_run.add_argument("--project", required=True, help="Project name (alphanumeric, '_', '-')")
    g = s_run.add_mutually_exclusive_group(required=True)
    g.add_argument("--prompt", help="Prompt string to send (transmitted via SSH stdin)")
    g.add_argument("--prompt-file", help="Path to a UTF-8 regular file containing the prompt")
    s_run.add_argument("--scratch", action="store_true", help="Route to a unique timestamped scratch directory")
    s_run.add_argument("--resume", help="Resume an explicit remote session_id bound to this project")
    s_run.add_argument("--model", help="Override model alias for this run")
    s_run.add_argument("--timeout", type=int, help="Override timeout in seconds (10..3600)")
    s_run.add_argument("--dry-run", action="store_true", help="Print sanitized run summary without executing")
    s_run.set_defaults(func=cmd_run)

    s_sync = sub.add_parser("sync", help="Safely sync source code between remote project and local directory via rsync")
    s_sync.add_argument("--project", required=True, help="Project name")
    s_sync.add_argument("--local", required=True, help="Local project directory (non-symlink)")
    s_sync.add_argument("--direction", choices=("pull", "push"), default="pull", help="pull (remote->local) or push (local->remote)")
    s_sync.add_argument("--scratch", action="store_true", help="Target scratch directory (use with caution)")
    s_sync.add_argument("--delete", action="store_true", help="Delete extraneous files at destination (requires --confirm-delete outside --dry-run)")
    s_sync.add_argument("--confirm-delete", action="store_true", help="Explicit confirmation required for real --delete sync")
    s_sync.add_argument("--max-delete", type=int, default=DEFAULT_MAX_DELETE, help=f"Safety cap on deleted files (default: {DEFAULT_MAX_DELETE}, max: {MAX_DELETE_LIMIT})")
    s_sync.add_argument("--exclude", action="append", help="Additional safe rsync exclude pattern (repeatable)")
    s_sync.add_argument("--dry-run", action="store_true", help="Run real non-writing rsync preview and report changed/deleted items")
    s_sync.set_defaults(func=cmd_sync)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(json.dumps({"ok": False, "error_type": "config_error", "error": str(exc)}, ensure_ascii=False))
        return 2
    except RunLockError as exc:
        print(json.dumps({
            "ok": False,
            "error_type": "concurrent_run_blocked",
            "lock_path": exc.lock_path,
            "holder": exc.holder,
            "error": str(exc),
        }, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
