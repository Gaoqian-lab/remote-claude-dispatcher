#!/usr/bin/env python3
"""Offline unit tests & local rsync integration tests for Remote Claude Dispatcher (rcd.py)."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rcd  # noqa: E402


VALID_CONFIG_TEXT = """\
# Comment line
RCD_SSH_HOST=203.0.113.10
RCD_SSH_PORT=2222
RCD_SSH_USER=claude
RCD_SSH_KEY=~/.ssh/id_test_rcd
RCD_SSH_STRICT_HOST_KEY=yes
RCD_REMOTE_USER=claude
RCD_CLAUDE_BIN=/home/claude/.local/bin/claude
RCD_DEFAULT_MODEL=
RCD_REMOTE_PROJECTS_ROOT=/data/projects
RCD_REMOTE_SCRATCH_ROOT=/data/scratch
RCD_PROJECT_OVERRIDES={"legacy_app":"/data/legacy_app"}
RCD_RUN_TIMEOUT=300
"""


class TestValidationAndConfig(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmp.name) / "config.env"
        self.cfg_path.write_text(VALID_CONFIG_TEXT, encoding="utf-8")
        os.chmod(self.cfg_path, 0o600)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_valid_config(self) -> None:
        cfg = rcd.load_config(self.cfg_path)
        self.assertEqual(cfg["host"], "203.0.113.10")
        self.assertEqual(cfg["port"], 2222)
        self.assertEqual(cfg["ssh_user"], "claude")
        self.assertEqual(cfg["remote_user"], "claude")
        self.assertEqual(cfg["strict_host_key"], "yes")
        self.assertTrue(cfg["ssh_key"].endswith("/.ssh/id_test_rcd"))
        self.assertEqual(cfg["project_overrides"], {"legacy_app": "/data/legacy_app"})
        self.assertEqual(cfg["run_timeout"], 300)

    def test_config_rejects_0644_and_symlink(self) -> None:
        os.chmod(self.cfg_path, 0o644)
        with self.assertRaises(rcd.ConfigError):
            rcd.load_config(self.cfg_path)
        os.chmod(self.cfg_path, 0o600)

        link = Path(self.tmp.name) / "link.env"
        link.symlink_to(self.cfg_path)
        with self.assertRaises(rcd.ConfigError):
            rcd.load_config(link)

    def test_invalid_fields_rejected(self) -> None:
        cases = [
            ("RCD_SSH_HOST=-oProxyCommand=evil", "host starting with dash"),
            ("RCD_SSH_HOST=bad host", "host with space"),
            ("RCD_SSH_PORT=0", "port 0"),
            ("RCD_SSH_PORT=99999", "port out of range"),
            ("RCD_SSH_PORT=²²", "non-ascii digits"),
            ("RCD_SSH_PORT=1234567890", "overlong digits"),
            ("RCD_SSH_USER=Root!", "invalid ssh user"),
            ("RCD_REMOTE_USER=root", "root remote user forbidden"),
            ("RCD_REMOTE_USER=bad;user", "invalid remote user"),
            ("RCD_SSH_KEY=/tmp/bad path/id", "key path with space"),
            ("RCD_SSH_STRICT_HOST_KEY=no", "unsafe strict host key"),
            ("RCD_CLAUDE_BIN=relative/claude", "relative claude bin"),
            ("RCD_REMOTE_PROJECTS_ROOT=/data/bad;rm", "shell metachar in remote path"),
            ("RCD_REMOTE_PROJECTS_ROOT=/data/has space", "space in remote path"),
            ("RCD_REMOTE_PROJECTS_ROOT=/etc", "system remote dir"),
            ("RCD_REMOTE_PROJECTS_ROOT=/single", "shallow remote path"),
            ("RCD_REMOTE_PROJECTS_ROOT=/data/../etc", "traversal in root"),
            ("RCD_PROJECT_OVERRIDES=not-json", "bad overrides json"),
            ("RCD_PROJECT_OVERRIDES=[\"list\"]", "overrides not dict"),
            ("RCD_PROJECT_OVERRIDES={\"../bad\":\"/data/x\"}", "bad override key"),
            ("RCD_PROJECT_OVERRIDES={\"ok\":\"/\"}", "root override forbidden"),
            ("RCD_RUN_TIMEOUT=5", "timeout too small"),
            ("RCD_RUN_TIMEOUT=9999", "timeout too large"),
        ]
        for override_line, desc in cases:
            with self.subTest(desc=desc):
                key = override_line.split("=", 1)[0]
                lines = [
                    override_line if ln.startswith(key + "=") else ln
                    for ln in VALID_CONFIG_TEXT.splitlines()
                ]
                p = Path(self.tmp.name) / "case.env"
                p.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.chmod(p, 0o600)
                with self.assertRaises(rcd.ConfigError):
                    rcd.load_config(p)

    def test_ipv6_host_formatting(self) -> None:
        self.assertEqual(rcd.validate_host("2001:db8::1"), "2001:db8::1")
        self.assertEqual(rcd.format_rsync_host("2001:db8::1"), "[2001:db8::1]")
        self.assertEqual(rcd.format_rsync_host("203.0.113.10"), "203.0.113.10")

    def test_validate_project_name_and_exclude(self) -> None:
        for ok_name in ("a", "my_app", "proj-01", "A1_b2-C3"):
            self.assertEqual(rcd.validate_project_name(ok_name), ok_name)
        for bad_name in ("", "../etc", "a/b", "a b", "a;rm", "$(id)", "`id`", "-leading", "_leading", "x" * 65):
            with self.assertRaises(rcd.ConfigError):
                rcd.validate_project_name(bad_name)

        self.assertEqual(rcd.validate_exclude_pattern("*.mp4"), "*.mp4")
        for bad_pat in ("!", "!clear", "- .env", "+ *", ":merge", ".git", "../x", "a b"):
            with self.subTest(bad_pat=bad_pat):
                with self.assertRaises(rcd.ConfigError):
                    rcd.validate_exclude_pattern(bad_pat)

    def test_resolve_remote_dir_unique_scratch(self) -> None:
        cfg = rcd.load_config(self.cfg_path)
        self.assertEqual(rcd.resolve_remote_dir(cfg, "demo_app"), "/data/projects/demo_app")
        self.assertEqual(rcd.resolve_remote_dir(cfg, "legacy_app"), "/data/legacy_app")
        fixed_now = dt.datetime(2026, 12, 25, 10, 20, 30)
        self.assertEqual(
            rcd.resolve_remote_dir(cfg, "quick_test", scratch=True, now=fixed_now, nonce="a1b2"),
            "/data/scratch/20261225-102030-a1b2-quick_test",
        )

    def test_local_sync_dir_boundaries(self) -> None:
        cfg = rcd.load_config(self.cfg_path)
        with self.assertRaises(rcd.ConfigError):
            rcd.validate_local_sync_dir(cfg, "/", direction="pull")
        with self.assertRaises(rcd.ConfigError):
            rcd.validate_local_sync_dir(cfg, str(Path.home()), direction="pull")

        real_dir = Path(self.tmp.name) / "real_proj"
        real_dir.mkdir()
        sym_dir = Path(self.tmp.name) / "sym_proj"
        sym_dir.symlink_to(real_dir)
        with self.assertRaises(rcd.ConfigError):
            rcd.validate_local_sync_dir(cfg, str(sym_dir), direction="pull")

        cfg["local_workspace_root"] = str(real_dir)
        outside = Path(self.tmp.name) / "other_proj"
        with self.assertRaises(rcd.ConfigError):
            rcd.validate_local_sync_dir(cfg, str(outside), direction="pull")
        with self.assertRaises(rcd.ConfigError):
            rcd.validate_local_sync_dir(cfg, str(real_dir), direction="pull")
        inside = real_dir / "app1"
        self.assertEqual(rcd.validate_local_sync_dir(cfg, str(inside), direction="pull"), inside.resolve())


class TestCommandBuilders(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = {
            "host": "203.0.113.10",
            "port": 2222,
            "ssh_user": "root",
            "remote_user": "claude",
            "ssh_key": "/tmp/id_rcd",
            "strict_host_key": "yes",
            "claude_bin": "/home/claude/.local/bin/claude",
            "projects_root": "/data/projects",
            "scratch_root": "/data/scratch",
            "local_workspace_root": "",
            "default_model": "",
            "project_overrides": {},
            "run_timeout": 600,
        }

    def test_hardened_ssh_and_stdin_run_command(self) -> None:
        cmd = rcd.build_remote_run_command(
            self.cfg,
            "/data/projects/demo_app",
            resume="sess_12345",
            model="claude-opus-4",
        )
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("ForwardAgent=no", cmd)
        self.assertIn("ForwardX11=no", cmd)
        self.assertIn("ClearAllForwardings=yes", cmd)
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertIn("PreferredAuthentications=publickey", cmd)
        self.assertIn("RequestTTY=no", cmd)
        remote_cmd = cmd[-1]
        self.assertTrue(remote_cmd.startswith("runuser -u claude -- bash -lc "))
        self.assertIn('id -u', remote_cmd)
        self.assertIn("--resume sess_12345", remote_cmd)
        self.assertIn("--model claude-opus-4", remote_cmd)
        self.assertNotIn("--dangerously-skip-permissions", remote_cmd)

    def test_same_user_skips_runuser(self) -> None:
        same_cfg = dict(self.cfg, ssh_user="claude", remote_user="claude")
        cmd = rcd.build_remote_run_command(same_cfg, "/data/projects/demo_app")
        self.assertTrue(cmd[-1].startswith("bash -lc "))
        self.assertNotIn("runuser", cmd[-1])

    def test_rsync_safe_flags(self) -> None:
        local = Path("/tmp/demo_local")
        cmd = rcd.build_rsync_command(
            self.cfg,
            "/data/projects/demo_app",
            local,
            direction="pull",
            delete=True,
            max_delete=25,
            dry_run=True,
            extra_excludes=["*.mp4"],
            use_protect_args=True,
        )
        self.assertIn("-rtvz", cmd)
        self.assertNotIn("-avz", cmd)
        self.assertIn("--no-links", cmd)
        self.assertIn("--no-owner", cmd)
        self.assertIn("--no-group", cmd)
        self.assertIn("--no-perms", cmd)
        self.assertIn("--no-devices", cmd)
        self.assertIn("--no-specials", cmd)
        self.assertIn("-s", cmd)
        self.assertIn("--max-delete=25", cmd)
        self.assertIn(".git", cmd)
        self.assertIn("*.sqlite-wal", cmd)
        self.assertIn("*.mp4", cmd)


class TestCLISubcommands(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self.tmp.name) / "config.env"
        self.history_path = Path(self.tmp.name) / "history.jsonl"
        self.lock_path = Path(self.tmp.name) / "run.lock"
        self._lock_patcher = mock.patch.object(rcd, "DEFAULT_LOCK_PATH", self.lock_path)
        self._lock_patcher.start()

    def tearDown(self) -> None:
        self._lock_patcher.stop()
        self.tmp.cleanup()

    def test_cmd_init_respects_rcd_config_and_0600(self) -> None:
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"RCD_CONFIG": str(self.cfg_path)}), redirect_stdout(buf):
            rc = rcd.main(["init"])
        self.assertEqual(rc, 0)
        self.assertEqual(stat.S_IMODE(self.cfg_path.stat().st_mode), 0o600)

        buf2 = io.StringIO()
        with mock.patch.dict(os.environ, {"RCD_CONFIG": str(self.cfg_path)}), redirect_stdout(buf2):
            rc2 = rcd.main(["init"])
        self.assertEqual(rc2, 1)

        buf3 = io.StringIO()
        with mock.patch.dict(os.environ, {"RCD_CONFIG": str(self.cfg_path)}), redirect_stdout(buf3):
            rc3 = rcd.main(["init", "--force"])
        self.assertEqual(rc3, 0)
        self.assertEqual(stat.S_IMODE(self.cfg_path.stat().st_mode), 0o600)

    def test_run_stdin_protocol_errors_timeout_and_cross_project_resume(self) -> None:
        self.cfg_path.write_text(VALID_CONFIG_TEXT, encoding="utf-8")
        os.chmod(self.cfg_path, 0o600)

        # 1. Dry-run hides raw prompt & key path
        buf_dry = io.StringIO()
        with redirect_stdout(buf_dry):
            rc_dry = rcd.main([
                "--config", str(self.cfg_path),
                "run", "--project", "demo_app", "--prompt", "TOP_SECRET_PROMPT_TEXT", "--dry-run",
            ])
        self.assertEqual(rc_dry, 0)
        self.assertNotIn("TOP_SECRET_PROMPT_TEXT", buf_dry.getvalue())
        self.assertNotIn("id_test_rcd", buf_dry.getvalue())

        # 2. Invalid --timeout 0 rejected
        buf_to0 = io.StringIO()
        with redirect_stdout(buf_to0):
            rc_to0 = rcd.main([
                "--config", str(self.cfg_path),
                "run", "--project", "demo_app", "--prompt", "hi", "--timeout", "0",
            ])
        self.assertEqual(rc_to0, 2)

        # 3. Valid run passes prompt via input= and records history (0600)
        fake_ok = subprocess.CompletedProcess(
            args=["ssh"], returncode=0,
            stdout=json.dumps({"session_id": "sess_abc999", "result": "Done", "is_error": False}),
            stderr="",
        )
        buf_ok = io.StringIO()
        with mock.patch.object(rcd, "DEFAULT_HISTORY_PATH", self.history_path), \
             mock.patch.object(subprocess, "run", return_value=fake_ok) as m_run, \
             redirect_stdout(buf_ok):
            rc = rcd.main(["--config", str(self.cfg_path), "run", "--project", "demo_app", "--prompt", "Hello via stdin"])
        self.assertEqual(rc, 0)
        self.assertEqual(m_run.call_args.kwargs.get("input"), "Hello via stdin")
        self.assertEqual(stat.S_IMODE(self.history_path.stat().st_mode), 0o600)

        # 4. Cross-project --resume refused
        buf_cross = io.StringIO()
        with mock.patch.object(rcd, "DEFAULT_HISTORY_PATH", self.history_path), redirect_stdout(buf_cross):
            rc_cross = rcd.main([
                "--config", str(self.cfg_path),
                "run", "--project", "other_app", "--resume", "sess_abc999", "--prompt", "hi",
            ])
        self.assertEqual(rc_cross, 2)
        self.assertIn("cross-project", buf_cross.getvalue())

        # 5. is_error: true returns ok: false
        fake_err = subprocess.CompletedProcess(
            args=["ssh"], returncode=0,
            stdout=json.dumps({"session_id": "sess_err1", "result": "Quota error", "is_error": True}),
            stderr="",
        )
        buf_err = io.StringIO()
        with mock.patch.object(rcd, "DEFAULT_HISTORY_PATH", self.history_path), \
             mock.patch.object(subprocess, "run", return_value=fake_err), \
             redirect_stdout(buf_err):
            rc_err = rcd.main(["--config", str(self.cfg_path), "run", "--project", "demo_app", "--prompt", "hi"])
        self.assertEqual(rc_err, 1)
        self.assertFalse(json.loads(buf_err.getvalue())["ok"])
        self.assertEqual(json.loads(buf_err.getvalue())["error_type"], "claude_error")

        # 6. Non-JSON output with exit 0 -> protocol_error
        fake_nonjson = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="plain text", stderr="")
        buf_nj = io.StringIO()
        with mock.patch.object(rcd, "DEFAULT_HISTORY_PATH", self.history_path), \
             mock.patch.object(subprocess, "run", return_value=fake_nonjson), \
             redirect_stdout(buf_nj):
            rc_nj = rcd.main(["--config", str(self.cfg_path), "run", "--project", "demo_app", "--prompt", "hi"])
        self.assertEqual(rc_nj, 1)
        self.assertEqual(json.loads(buf_nj.getvalue())["error_type"], "protocol_error")

        # 7. TimeoutExpired returns structured JSON + exit 124
        buf_to = io.StringIO()
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=10)), \
             redirect_stdout(buf_to):
            rc_to = rcd.main(["--config", str(self.cfg_path), "run", "--project", "demo_app", "--prompt", "hi", "--timeout", "10"])
        self.assertEqual(rc_to, 124)
        self.assertEqual(json.loads(buf_to.getvalue())["error_type"], "timeout")

    def test_sync_delete_requires_confirm_and_dry_run_no_mkdir(self) -> None:
        self.cfg_path.write_text(VALID_CONFIG_TEXT, encoding="utf-8")
        os.chmod(self.cfg_path, 0o600)
        nonexistent_local = Path(self.tmp.name) / "will_not_be_created"

        buf_del = io.StringIO()
        with redirect_stdout(buf_del):
            rc_del = rcd.main([
                "--config", str(self.cfg_path),
                "sync", "--project", "demo_app", "--local", str(nonexistent_local), "--direction", "pull", "--delete",
            ])
        self.assertEqual(rc_del, 2)
        self.assertFalse(nonexistent_local.exists())

        fake_rsync = subprocess.CompletedProcess(
            args=["rsync"], returncode=0,
            stdout=">f+++++++++ app.py\n*deleting   old.py\n",
            stderr="",
        )
        buf_dry = io.StringIO()
        with mock.patch.object(subprocess, "run", return_value=fake_rsync), redirect_stdout(buf_dry):
            rc_dry = rcd.main([
                "--config", str(self.cfg_path),
                "sync", "--project", "demo_app", "--local", str(nonexistent_local), "--direction", "pull", "--dry-run", "--delete",
            ])
        self.assertEqual(rc_dry, 0)
        self.assertFalse(nonexistent_local.exists())
        payload = json.loads(buf_dry.getvalue())
        self.assertEqual(payload["changed"], ["app.py"])
        self.assertEqual(payload["to_delete"], ["old.py"])


@unittest.skipUnless(shutil.which("rsync"), "rsync binary not installed")
class TestLocalRsyncIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "remote_sim"
        self.dst = Path(self.tmp.name) / "local_sim"
        self.src.mkdir()
        self.dst.mkdir()
        (self.src / "main.py").write_text("print('ok')\n", encoding="utf-8")
        (self.src / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.src / "app.db").write_text("db\n", encoding="utf-8")
        (self.src / "app.sqlite-wal").write_text("wal\n", encoding="utf-8")
        (self.src / ".git").write_text("gitdir: /tmp/x\n", encoding="utf-8")
        (self.src / "escape_link").symlink_to("/etc/hosts")
        (self.dst / "stale1.py").write_text("old1\n", encoding="utf-8")
        (self.dst / "stale2.py").write_text("old2\n", encoding="utf-8")
        (self.dst / ".env").write_text("LOCAL_SECRET=keep\n", encoding="utf-8")

        self.cfg = {
            "host": "203.0.113.10",
            "port": 22,
            "ssh_user": "claude",
            "remote_user": "claude",
            "ssh_key": "",
            "strict_host_key": "yes",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_real_rsync_dry_run_secrets_symlinks_and_max_delete(self) -> None:
        # 1. Real dry-run does not modify destination
        dry_cmd = rcd.build_rsync_command(
            self.cfg, "/data/projects/demo", self.dst,
            direction="pull", delete=True, max_delete=10, dry_run=True,
            local_only_source=self.src,
        )
        r_dry = subprocess.run(dry_cmd, text=True, capture_output=True, timeout=15)
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertFalse((self.dst / "main.py").exists())
        self.assertTrue((self.dst / "stale1.py").exists())

        # 2. Real sync without delete copies main.py, skips secrets & symlinks
        pull_cmd = rcd.build_rsync_command(
            self.cfg, "/data/projects/demo", self.dst,
            direction="pull", delete=False, dry_run=False,
            local_only_source=self.src,
        )
        r_pull = subprocess.run(pull_cmd, text=True, capture_output=True, timeout=15)
        self.assertEqual(r_pull.returncode, 0, r_pull.stderr)
        self.assertTrue((self.dst / "main.py").is_file())
        self.assertEqual((self.dst / ".env").read_text(encoding="utf-8"), "LOCAL_SECRET=keep\n")
        self.assertFalse((self.dst / "app.db").exists())
        self.assertFalse((self.dst / "app.sqlite-wal").exists())
        self.assertFalse((self.dst / ".git").exists())
        self.assertFalse((self.dst / "escape_link").exists())

        # 3. --max-delete=1 caps deletion so stale2 survives (rsync returns code 25 when max-delete hit)
        cap_cmd = rcd.build_rsync_command(
            self.cfg, "/data/projects/demo", self.dst,
            direction="pull", delete=True, max_delete=1, dry_run=False,
            local_only_source=self.src,
        )
        r_cap = subprocess.run(cap_cmd, text=True, capture_output=True, timeout=15)
        self.assertIn(r_cap.returncode, (0, 25), r_cap.stderr)
        remaining_stales = sum(1 for name in ("stale1.py", "stale2.py") if (self.dst / name).exists())
        self.assertGreaterEqual(remaining_stales, 1)
        # Local .env must still be untouched even with --delete
        self.assertEqual((self.dst / ".env").read_text(encoding="utf-8"), "LOCAL_SECRET=keep\n")


class RunLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rcd-lock-"))
        os.chmod(self.tmp, 0o700)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_exclusive_lock_blocks_concurrent_run_and_releases_cleanly(self) -> None:
        lock_path = self.tmp / "run.lock"
        with rcd.acquire_run_lock("proj_a", lock_path=lock_path):
            self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)
            with self.assertRaises(rcd.RunLockError) as ctx:
                with rcd.acquire_run_lock("proj_b", lock_path=lock_path):
                    pass
            self.assertEqual(ctx.exception.holder.get("project"), "proj_a")
            self.assertEqual(ctx.exception.holder.get("pid"), os.getpid())
        # Released cleanly: subsequent acquisition must succeed
        with rcd.acquire_run_lock("proj_b", lock_path=lock_path):
            data = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertEqual(data["project"], "proj_b")

    def test_lock_rejects_symlink_and_loose_permissions(self) -> None:
        real_file = self.tmp / "target.txt"
        real_file.write_text("x", encoding="utf-8")
        os.chmod(real_file, 0o600)
        sym = self.tmp / "run.lock"
        sym.symlink_to(real_file)
        with self.assertRaises(rcd.ConfigError):
            with rcd.acquire_run_lock("proj_a", lock_path=sym):
                pass
        sym.unlink()

        loose = self.tmp / "loose.lock"
        loose.write_text("", encoding="utf-8")
        os.chmod(loose, 0o644)
        with self.assertRaises(rcd.ConfigError):
            with rcd.acquire_run_lock("proj_a", lock_path=loose):
                pass

        exec_bit = self.tmp / "exec.lock"
        exec_bit.write_text("", encoding="utf-8")
        os.chmod(exec_bit, 0o700)
        with self.assertRaises(rcd.ConfigError):
            with rcd.acquire_run_lock("proj_a", lock_path=exec_bit):
                pass

    def test_lock_fails_closed_when_fcntl_unavailable_and_cli_blocks_concurrent_run(self) -> None:
        lock_path = self.tmp / "run.lock"
        with mock.patch.object(rcd, "fcntl", None):
            with self.assertRaises(rcd.ConfigError):
                with rcd.acquire_run_lock("proj_a", lock_path=lock_path):
                    pass

        cfg_path = self.tmp / "config.env"
        cfg_path.write_text(VALID_CONFIG_TEXT, encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        buf = io.StringIO()
        with rcd.acquire_run_lock("proj_a", lock_path=lock_path):
            with mock.patch.object(rcd, "DEFAULT_LOCK_PATH", lock_path), \
                 mock.patch.object(rcd.subprocess, "run") as mock_ssh, \
                 redirect_stdout(buf):
                code = rcd.main(["--config", str(cfg_path), "run", "--project", "proj_b", "--prompt", "hi"])
            self.assertEqual(code, 2)
            self.assertEqual(mock_ssh.call_count, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["error_type"], "concurrent_run_blocked")
            self.assertEqual(payload["holder"].get("project"), "proj_a")

    def test_windows_msvcrt_lock_acquire_block_and_unlock(self) -> None:
        lock_path = self.tmp / "win.lock"
        calls: list[tuple[int, int]] = []

        class FakeMsvcrt:
            LK_NBLCK = 2
            LK_UNLCK = 0

            def __init__(self, busy: bool = False) -> None:
                self.busy = busy

            def locking(self, _fd: int, mode: int, nbytes: int) -> None:
                calls.append((mode, nbytes))
                if mode == self.LK_NBLCK and self.busy:
                    raise OSError("locked by another process")

        with mock.patch.object(rcd.os, "name", "nt"), \
             mock.patch.object(rcd, "msvcrt", FakeMsvcrt(busy=False)):
            with rcd.acquire_run_lock("win_proj", lock_path=lock_path):
                pass
        self.assertEqual(calls, [(2, 1), (0, 1)])

        with mock.patch.object(rcd.os, "name", "nt"), \
             mock.patch.object(rcd, "msvcrt", FakeMsvcrt(busy=True)):
            with self.assertRaises(rcd.RunLockError):
                with rcd.acquire_run_lock("win_proj", lock_path=lock_path):
                    pass

        with mock.patch.object(rcd.os, "name", "nt"), \
             mock.patch.object(rcd, "msvcrt", None):
            with self.assertRaises(rcd.ConfigError):
                with rcd.acquire_run_lock("win_proj", lock_path=lock_path):
                    pass


if __name__ == "__main__":
    unittest.main()
