#!/usr/bin/env python3
"""Unit and loopback integration tests for show-me-open."""

from __future__ import annotations

import contextlib
import http.client
import importlib.util
import io
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "skills" / "show-me" / "scripts" / "show-me-open.py"
spec = importlib.util.spec_from_file_location("show_me_open", SCRIPT)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)


class ShowMeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.directory = self.temp / "views"
        self.sample = self.temp / "show-me-流程 #1?.htm"
        self.body = "<!doctype html><p>你好，preview!</p>".encode()
        self.sample.write_bytes(self.body)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("SHOW_ME_", "SSH_")) and key not in ("DISPLAY", "WAYLAND_DISPLAY")
        }
        self.env.update(SHOW_ME_DIR=str(self.directory), SHOW_ME_PORT=str(self.port),
                        XDG_CONFIG_HOME=str(self.temp / "config"))
        self.addCleanup(self.cli, "--stop")

    def cli(self, *args, env=None, timeout=5):
        return subprocess.run(
            [str(SCRIPT), *map(str, args)], env=self.env if env is None else env,
            text=True, capture_output=True, timeout=timeout, check=False,
        )

    def start(self, *, env=None):
        result = self.cli("--no-browser", self.sample, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return urlsplit(result.stdout.splitlines()[0])

    def request(self, path, *, method="GET", headers=None):
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)) as conn:
            conn.request(method, path, headers=headers or {})
            with conn.getresponse() as response:
                return response.status, dict(response.getheaders()), response.read()

    def read_state(self):
        return json.loads((self.directory / "server.json").read_text())

    def test_dir_creation_and_permissions(self):
        result = self.cli("--dir")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.directory))
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(self.cli("--dir").stdout, result.stdout)
        self.directory.chmod(0o755)
        self.assertEqual(self.cli("--dir").returncode, 2)
        self.directory.chmod(0o700)

        env = {**self.env, "XDG_CACHE_HOME": str(self.temp / "cache")}
        del env["SHOW_ME_DIR"]
        result = self.cli("--dir", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.temp / "cache" / "show-me"))

    def test_copy_and_open_in_local_gui(self):
        env = {**self.env, "DISPLAY": ":0"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(mod.subprocess, "run") as opener, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(mod.main([str(self.sample)]), 0)
            target = self.directory / self.sample.name
            self.assertEqual(target.read_bytes(), self.body)
            self.assertIn("Opened", out.getvalue())
            self.assertEqual(opener.call_args.args[0], ["xdg-open", str(target)])
            self.assertLessEqual(opener.call_args.kwargs["timeout"], 5)

            self.sample.write_text("revised")
            self.assertEqual(mod.main([str(self.sample)]), 0)
            self.assertEqual(target.read_text(), "revised")

            alias = self.temp / "view-alias"
            alias.symlink_to(self.directory, target_is_directory=True)
            inode = target.stat().st_ino
            self.assertEqual(mod.main([str(alias / target.name)]), 0)
            self.assertEqual(target.stat().st_ino, inode)

    def test_gui_opener_failures_fall_back_to_server(self):
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=True), \
                mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(mod.subprocess, "run", side_effect=subprocess.TimeoutExpired("xdg-open", 3)) as opener, \
                mock.patch.object(mod, "ensure_server") as server, mock.patch.object(mod, "print_server_view"):
            with mock.patch.dict(os.environ, self.env):
                self.assertEqual(mod.main([str(self.sample)]), 0)
            self.assertEqual(opener.call_args.args[0][0], "xdg-open")
            server.assert_called_once_with(self.directory, self.port, 14400, "127.0.0.1")

    def test_ssh_overrides_gui_and_adds_nondefault_ssh_port(self):
        for platform, ssh_env in (
            ("darwin", {"SSH_CONNECTION": "2001:db8::10 52132 fe80::20%eth0 2222"}),
            ("linux", {"SSH_TTY": "/dev/pts/7"}),
        ):
            with self.subTest(platform=platform), mock.patch.dict(os.environ, {"DISPLAY": ":0", **ssh_env}, clear=True), \
                    mock.patch.object(sys, "platform", platform), mock.patch.object(mod.subprocess, "run") as opener:
                self.assertFalse(mod.try_browser(self.sample))
                opener.assert_not_called()

        env = {**self.env, "DISPLAY": ":55", "SSH_CONNECTION": "2001:db8::10 52132 fe80::20%eth0 2222", "LOGNAME": "reviewer"}
        env.pop("USER", None)
        result = self.cli(self.sample, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Run on your local machine, then open the URL:", result.stdout)
        self.assertIn(f"ssh -N -L {self.port}:127.0.0.1:{self.port} -p 2222 reviewer@fe80::20", result.stdout)
        self.assertNotIn("%eth0", result.stdout)

    def test_rejects_bad_names_and_symlink_input(self):
        bad_link = self.temp / "symlink.html"
        bad_link.symlink_to(self.sample)
        bad_paths = [bad_link, self.temp / "absent.html"]
        for name in (".hidden.html", "double..dot.html", "back\\slash.html", "line\nbreak.html", "not-html.txt"):
            path = self.temp / name
            path.write_bytes(self.body)
            bad_paths.append(path)
        for path in bad_paths:
            with self.subTest(name=path.name):
                self.assertEqual(self.cli(path).returncode, 2)

    def test_detached_server_serves_quoted_utf8_view_with_headers(self):
        # capture_output + timeout in start() detects a daemon retaining the CLI pipes.
        url = self.start()
        self.assertEqual((url.hostname, url.port), ("127.0.0.1", self.port))
        self.assertTrue(url.path.endswith("show-me-%E6%B5%81%E7%A8%8B%20%231%3F.htm"), url.path)
        status, headers, body = self.request(url.path)
        self.assertEqual((status, body), (200, self.body))
        self.assertEqual(headers.get("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        status, headers, body = self.request(url.path, method="HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(headers.get("Content-Length"), str(len(self.body)))
        self.assertEqual((self.directory / self.sample.name).read_bytes(), self.body)

    def test_server_restricts_raw_paths_and_authenticates_control_probe(self):
        url = self.start()
        state = self.read_state()
        self.assertEqual(state.keys(), {"pid", "port", "url_token", "control_token", "dir", "host"})
        self.assertEqual(stat.S_IMODE((self.directory / "server.json").stat().st_mode), 0o600)
        self.assertNotEqual(state["url_token"], state["control_token"])
        prefix, name = url.path.rsplit("/", 1)
        (self.directory / "escape.html").symlink_to(self.sample)
        (self.directory / ".hidden.html").write_bytes(self.body)
        (self.directory / "nested").mkdir()
        (self.directory / "nested" / "file.html").write_bytes(self.body)

        for path in (
            "/", f"{prefix}/", f"/{name}", f"/bad-token/{name}", "/server.log", "/server.pid", "/server.json",
            f"{prefix}/server.json", f"{prefix}/server.log", f"{prefix}/.hidden.html", f"{prefix}/escape.html",
            f"{prefix}/nested/file.html", f"{prefix}/nested%2ffile.html", f"{prefix}/../{name}",
            f"{prefix}/%2e%2e/{name}", f"{prefix}/%2e%2e%2f{name}", f"{prefix}/%5C{name}",
            f"/{prefix}/{name}", f"/{state['control_token']}/{name}",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request(f"{prefix}/escape.html", method="HEAD")[0], 404)
        self.assertEqual(self.request(url.path, method="POST")[0], 404)

        for token in (None, "bad-token", state["url_token"]):
            headers = {"X-Show-Me-Token": token} if token is not None else {}
            self.assertEqual(self.request("/.show-me-server", headers=headers)[0], 404)
        status, _, body = self.request("/.show-me-server", headers={"X-Show-Me-Token": state["control_token"]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"dir": str(self.directory)})
        self.assertEqual((self.directory / "server.log").read_bytes(), b"")

    def test_reuses_server_and_always_prints_tunnel_hint(self):
        url = self.start()
        state = self.read_state()
        other_view = self.temp / "another.html"
        other_view.write_text("<p>Another view</p>")
        # A browser preconnect with no request must not block readiness or serving.
        with socket.create_connection(("127.0.0.1", self.port), timeout=1):
            result = self.cli("--no-browser", other_view)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.read_state(), state)
            self.assertIn(f"ssh -N -L {self.port}:127.0.0.1:{self.port}", result.stdout)
            self.assertIn("<ssh-host>", result.stdout)
            self.assertIn("~/.ssh/config", result.stdout)
            self.assertEqual(self.request(urlsplit(result.stdout.splitlines()[0]).path)[0], 200)
        self.assertEqual(self.request(url.path)[0], 200)

    def test_bind_ssh_serves_directly_on_the_ssh_address_without_tunnel(self):
        # 127.0.0.2 stands in for the SSH server's address: distinct from 127.0.0.1, bindable on Linux.
        env = dict(self.env, SHOW_ME_BIND="ssh", SSH_CONNECTION="10.0.0.5 51000 127.0.0.2 22")
        result = self.cli("--no-browser", self.sample, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        url = urlsplit(result.stdout.splitlines()[0])
        self.assertEqual((url.hostname, url.port), ("127.0.0.2", self.port))
        self.assertNotIn("ssh -N", result.stdout)
        self.assertIn("directly in your browser", result.stdout)
        with contextlib.closing(http.client.HTTPConnection("127.0.0.2", self.port, timeout=2)) as conn:
            conn.request("GET", url.path)
            with conn.getresponse() as response:
                self.assertEqual((response.status, response.read()), (200, self.body))
        # Switching back to loopback while it runs must not orphan the daemon.
        self.assertEqual(self.cli("--no-browser", self.sample).returncode, 3)
        self.assertEqual(self.cli("--stop", env=env).returncode, 0)

    def test_config_file_supplies_bind_when_env_is_unset(self):
        config = self.temp / "config" / "show-me"
        config.mkdir(parents=True)
        (config / "config").write_text("# comment\nexport SHOW_ME_BIND=ssh\n")
        env = dict(self.env, SSH_CONNECTION="10.0.0.5 51000 127.0.0.2 22")
        result = self.cli("--no-browser", self.sample, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(urlsplit(result.stdout.splitlines()[0]).hostname, "127.0.0.2")
        self.assertEqual(self.cli("--stop", env=env).returncode, 0)
        env["SHOW_ME_BIND"] = "loopback"  # the environment overrides the file
        result = self.cli("--no-browser", self.sample, env=env)
        self.assertIn("ssh -N", result.stdout)

    def test_bind_rejects_wildcard_and_missing_ssh_connection(self):
        for env in (dict(self.env, SHOW_ME_BIND="0.0.0.0"), dict(self.env, SHOW_ME_BIND="ssh"),
                    dict(self.env, SHOW_ME_BIND="example.com")):
            result = self.cli("--no-browser", self.sample, env=env)
            self.assertEqual(result.returncode, 2, (env["SHOW_ME_BIND"], result.stderr))
            self.assertIn("SHOW_ME_BIND", result.stderr)

    def test_port_conflict_with_unrelated_listener(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            result = self.cli("--no-browser", self.sample, env={**self.env, "SHOW_ME_PORT": str(listener.getsockname()[1])})
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("SHOW_ME_PORT", result.stderr)

    def test_port_conflict_with_server_for_another_directory(self):
        url = self.start()
        env = {**self.env, "SHOW_ME_DIR": str(self.temp / "another-dir")}
        self.addCleanup(self.cli, "--stop", env=env)
        result = self.cli("--no-browser", self.sample, env=env)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(self.request(url.path)[0], 200)

    def test_stop_uses_recorded_port(self):
        url = self.start()
        env = self.env.copy()
        del env["SHOW_ME_PORT"]
        result = self.cli("--stop", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.directory / "server.json").exists())
        with self.assertRaises(ConnectionRefusedError):
            self.request(url.path)
        self.assertEqual(self.cli("--stop").returncode, 0)

    def test_stop_leaves_foreign_pid_and_start_replaces_stale_state(self):
        self.assertEqual(self.cli("--dir").returncode, 0)
        with subprocess.Popen(["sleep", "30"]) as foreign:
            try:
                state = dict(pid=foreign.pid, port=self.port, url_token="url", control_token="control", dir=str(self.directory))
                (self.directory / "server.json").write_text(json.dumps(state))
                self.assertEqual(self.cli("--stop").returncode, 0)
                self.assertIsNone(foreign.poll())
                self.start()
                self.assertNotEqual(self.read_state()["pid"], foreign.pid)
            finally:
                foreign.terminate()

    @unittest.skipUnless(Path("/proc/self/cmdline").is_file(), "ownership fallback uses procfs")
    def test_stop_checks_proc_when_control_probe_fails(self):
        url = self.start()
        probe = mod.probe

        def miss_first_probe(state, timeout=1):
            if mocked.call_count == 1:
                return False
            return probe(state, timeout)

        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(mod, "probe", side_effect=miss_first_probe) as mocked, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.main(["--stop"]), 0)
        with self.assertRaises(ConnectionRefusedError):
            self.request(url.path)

    def test_idle_server_self_exits(self):
        url = self.start(env={**self.env, "SHOW_ME_IDLE_SEC": "0.8"})
        self.assertEqual(self.request(url.path)[0], 200)
        time.sleep(0.5)
        # A connection that sends no HTTP request does not extend the idle time.
        with socket.create_connection(("127.0.0.1", self.port), timeout=1):
            time.sleep(0.5)
            with self.assertRaises(ConnectionRefusedError):
                self.request(url.path)

    def test_installer_advertises_the_helper(self):
        result = subprocess.run([str(REPO_ROOT / "install.sh"), "--list"], text=True, capture_output=True, check=True)
        self.assertTrue(re.search(r"^show-me\s+cli: show-me-open$", result.stdout, re.MULTILINE), result.stdout)


if __name__ == "__main__":
    unittest.main()
