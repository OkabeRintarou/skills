#!/usr/bin/env python3
"""Unit and isolated-session smoke tests for scripts/herdr-orch-watch.py."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "skills" / "orch-manager" / "scripts" / "herdr-orch-watch.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

spec = importlib.util.spec_from_file_location("herdr_orch_watch", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["herdr_orch_watch"] = mod
spec.loader.exec_module(mod)


def make_agent(
    pane_id: str,
    *,
    name: str | None = None,
    status: str = "idle",
    workspace_id: str = "w1",
    tab_id: str = "w1:t1",
    kind: str = "copilot",
    completion_seq: int | None = None,
    state_change_seq: int = 0,
    revision: int = 1,
) -> dict[str, Any]:
    return {
        "pane_id": pane_id,
        "workspace_id": workspace_id,
        "tab_id": tab_id,
        "terminal_id": f"term-{pane_id}",
        "name": name,
        "agent": kind,
        "display_agent": kind,
        "agent_status": status,
        "completion_seq": completion_seq,
        "state_change_seq": state_change_seq,
        "revision": revision,
        "focused": False,
    }


class FakeHerdr:
    def __init__(self) -> None:
        self.agents: list[dict[str, Any]] = []
        self.reads: dict[str, str] = {}
        self.prompts: list[tuple[str, str]] = []
        self.prompt_error: dict[str, str] | None = None
        self.advance_on_prompt = False
        self.read_rows = 20
        self.prompt_commands: list[list[str]] = []
        self.panes: dict[str, dict[str, Any]] = {}
        self.tabs: list[list[str]] = []
        self.runs: list[tuple[str, str]] = []
        self.start_on_run = True
        self.started: list[list[str]] = []
        self.keys: list[list[str]] = []
        self.start_status = "idle"
        self.start_error = ""
        self.closed: list[str] = []

    def _pane_cmd(self, cmd: Sequence[str], args: list[str]) -> subprocess.CompletedProcess[str]:
        def ok(result: dict[str, Any]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": "p", "result": result}), "")
        def missing(pid: str) -> subprocess.CompletedProcess[str]:
            err = {"error": {"code": "pane_not_found", "message": f"pane {pid} not found"}}
            return subprocess.CompletedProcess(cmd, 1, "", json.dumps(err))
        if args[:2] == ["tab", "create"]:
            self.tabs.append(args)
            new = f"w1:p{len(self.tabs) + 10}"
            self.panes[new] = {"workspace_id": "w1", "procs": []}
            return ok({"tab": {"tab_id": f"w1:t{len(self.tabs) + 10}"}, "root_pane": {"pane_id": new}})
        op = args[1]
        if op == "list":
            return ok({"panes": [{"pane_id": pid, **meta} for pid, meta in self.panes.items()]})
        if op == "process-info":
            pid = args[args.index("--pane") + 1]
            if pid not in self.panes:
                return missing(pid)
            procs = self.panes[pid].get("procs", [])
            return ok({"process_info": {"pane_id": pid, "shell_pid": 100,
                                        "foreground_process_group_id": 200 if procs else 100,
                                        "foreground_processes": procs}})
        if op == "run":
            pid, command = args[2], args[3]
            if pid not in self.panes:
                return missing(pid)
            self.runs.append((pid, command))
            if self.start_on_run:
                self.panes[pid]["procs"] = [{"argv": shlex.split(command), "cwd": "/"}]
            return ok({"type": "ok"})
        if op == "rename":
            return ok({"pane": {"pane_id": args[2], "label": args[3]}})
        if op == "close":
            self.closed.append(args[2])
            self.panes.pop(args[2], None)
            return ok({"type": "ok"})
        if op == "send-keys":
            pid = args[2]
            if pid not in self.panes:
                return missing(pid)
            if "C-c" in args[3:]:
                self.panes[pid]["procs"] = []
            return ok({"type": "ok"})
        return subprocess.CompletedProcess(cmd, 2, "", f"unexpected cmd: {cmd}")

    def runner(self, cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        # Strip leading binary and optional --session/--machine
        args = list(cmd[1:])
        while args and args[0] in ("--session", "--machine"):
            args = args[2:]

        if args[:2] == ["agent", "list"]:
            payload = {"id": "1", "result": {"type": "agent_list", "agents": self.agents}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

        if args[:2] == ["agent", "get"]:
            target = args[2]
            for a in self.agents:
                if a["pane_id"] == target or a.get("name") == target:
                    payload = {"id": "2", "result": {"type": "agent_get", "agent": a}}
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
            err = {"error": {"code": "not_found", "message": f"unknown agent {target}"}}
            return subprocess.CompletedProcess(cmd, 1, "", json.dumps(err))

        if args[:2] == ["agent", "read"]:
            target = args[2]
            agent = next((a for a in self.agents if a["pane_id"] == target or a.get("name") == target), None)
            if agent and agent["agent_status"] in ("working", "blocked") and "--lines" in args:
                if int(args[args.index("--lines") + 1]) > self.read_rows:
                    err = {"error": {"code": "agent_not_idle", "message": "use visible for active pane"}}
                    return subprocess.CompletedProcess(cmd, 1, "", json.dumps(err))
            name = agent.get("name") if agent else target
            return subprocess.CompletedProcess(cmd, 0, self.reads.get(target, self.reads.get(name, "")), "")

        if args[:2] == ["agent", "prompt"]:
            self.prompt_commands.append(args)
            target, text = args[2], args[3]
            if self.prompt_error:
                return subprocess.CompletedProcess(cmd, 1, "", json.dumps({"error": self.prompt_error}))
            self.prompts.append((target, text))
            agent = next((a for a in self.agents if a["pane_id"] == target or a.get("name") == target), None)
            if text == "/exit" and agent:
                pid = agent["pane_id"]
                self.agents = [a for a in self.agents if a["pane_id"] != pid]
                if pid in self.panes:
                    self.panes[pid]["procs"] = []
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": "4", "result": {"type": "ok"}}), "")
            if self.advance_on_prompt and agent:
                agent["state_change_seq"] += 1
                agent["agent_status"] = "working"
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"id": "4", "result": {"type": "ok"}}), "")

        if args[:2] == ["agent", "start"]:
            self.started.append(args)
            if self.start_error:
                return subprocess.CompletedProcess(cmd, 1, "", json.dumps({"error": {"code": self.start_error, "message": "x"}}))
            name, pane = args[2], args[args.index("--pane") + 1]
            kind = args[args.index("--kind") + 1] if "--kind" in args else "copilot"
            extra = args[args.index("--") + 1:] if "--" in args else []
            self.agents = [a for a in self.agents if a["pane_id"] != pane]
            self.agents.append(make_agent(pane, name=name, kind=kind, status=self.start_status))
            if pane in self.panes:
                self.panes[pane]["procs"] = [{"argv": [kind, *extra], "cwd": "/"}]
            if self.start_status == "blocked":
                return subprocess.CompletedProcess(cmd, 1, "", json.dumps({"error": {"code": "agent_not_ready", "message": "blocked"}}))
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"type": "ok"}}), "")

        if args[:2] == ["agent", "send-keys"]:
            self.keys.append(args[2:])
            agent = next(a for a in self.agents if a.get("name") == args[2])
            agent["agent_status"] = "idle"
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"type": "ok"}}), "")

        if args[:1] in (["pane"], ["tab"]):
            return self._pane_cmd(cmd, args)

        return subprocess.CompletedProcess(cmd, 2, "", f"unexpected cmd: {cmd}")


class EnsureWatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-ensure-test-"))
        self.orch_dir = (self.tmp / ".orch").resolve()
        self.fake = FakeHerdr()
        self.fake.agents = [make_agent("w1:p1", name="manager", status="working")]
        self.fake.panes = {"w1:p1": {"workspace_id": "w1", "procs": [{"argv": ["copilot"], "cwd": "/"}]}}
        self.client = mod.HerdrClient(runner=self.fake.runner)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ensure(self, *extra: str) -> int:
        args = mod.build_parser().parse_args(["ensure-watcher", "--orch-dir", str(self.orch_dir), "--manager", "manager",
                                              "--start-timeout", "1", *extra])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return mod.cmd_ensure_watcher(args, self.client)

    def recorded_pane(self) -> str:
        return json.loads((self.orch_dir / "watcher.json").read_text(encoding="utf-8"))["pane_id"]

    def test_starts_watcher_in_own_tab_then_is_idempotent(self) -> None:
        self.assertEqual(self.ensure("--", "--stall-sec", "900"), 0)
        self.assertEqual(len(self.fake.tabs), 1)
        tab = self.fake.tabs[0]
        self.assertEqual(tab[tab.index("--workspace") + 1], "w1")
        self.assertEqual(tab[tab.index("--label") + 1], "orch-watcher")
        self.assertIn("--no-focus", tab)
        pane, command = self.fake.runs[0]
        argv = shlex.split(command)
        self.assertEqual(pane, self.recorded_pane())
        self.assertIn("watch", argv)
        self.assertEqual(argv[argv.index("--orch-dir") + 1], str(self.orch_dir))
        self.assertEqual(argv[argv.index("--notify") + 1], "manager")
        self.assertEqual(argv[-2:], ["--stall-sec", "900"])

        self.assertEqual(self.ensure(), 0)
        self.assertEqual((len(self.fake.tabs), len(self.fake.runs)), (1, 1))

    def test_restarts_in_idle_recorded_pane_and_replaces_gone_pane(self) -> None:
        self.assertEqual(self.ensure(), 0)
        pane = self.recorded_pane()
        self.fake.panes[pane]["procs"] = []  # watcher exited, shell idle
        self.assertEqual(self.ensure(), 0)
        self.assertEqual(len(self.fake.tabs), 1)
        self.assertEqual([p for p, _ in self.fake.runs], [pane, pane])

        del self.fake.panes[pane]  # pane closed
        self.assertEqual(self.ensure(), 0)
        self.assertEqual(len(self.fake.tabs), 2)
        self.assertNotEqual(self.recorded_pane(), pane)

    def test_does_not_hijack_busy_pane_and_adopts_existing_watcher(self) -> None:
        self.assertEqual(self.ensure(), 0)
        pane = self.recorded_pane()
        self.fake.panes[pane]["procs"] = [{"argv": ["vim"], "cwd": "/"}]
        self.fake.panes["w1:p50"] = {"workspace_id": "w1", "procs": [{
            "argv": ["herdr-orch-watch", "watch", "--orch-dir", ".orch", "--notify", "manager"],
            "cwd": str(self.tmp)}]}
        self.assertEqual(self.ensure(), 0)
        self.assertEqual(self.recorded_pane(), "w1:p50")
        self.assertEqual((len(self.fake.tabs), len(self.fake.runs)), (1, 1))

    def test_reports_failure_when_watcher_does_not_start(self) -> None:
        self.fake.start_on_run = False
        self.assertEqual(self.ensure(), 5)
        self.assertFalse((self.orch_dir / "watcher.json").exists())

    def test_restart_replaces_running_watcher_in_same_tab_preserving_args(self) -> None:
        self.assertEqual(self.ensure("--", "--stall-sec", "900", "--clear-after", "6"), 0)
        pane = self.recorded_pane()
        self.assertEqual(self.ensure("--restart"), 0)
        self.assertEqual(len(self.fake.tabs), 1)
        self.assertEqual([p for p, _ in self.fake.runs], [pane, pane])
        self.assertEqual(shlex.split(self.fake.runs[1][1])[-4:], ["--stall-sec", "900", "--clear-after", "6"])


COPILOT_APPROVAL_DIALOG = """ ● Verify hello.txt content and byte count
 ! Set and verify exact two-byte contents · awaiting approval
╭──────────────────────────────────────────────╮
│ Set and verify exact two-byte contents        │
│ ──────────────────────────────────────────── │
│ ╭──────────────────────────────────────────╮ │
│ │ truncate -s 2 hello.txt && test -s hello.txt │ │
│ ╰──────────────────────────────────────────╯ │
│                                              │
│ Do you want to run this command?             │
│                                              │
│ ❯ 1. Yes                                     │
│   2. No, and tell Copilot what to do differently (Esc to stop) │
│                                              │
│ ↑/↓ to navigate · enter to select · esc to cancel │
╰──────────────────────────────────────────────╯
"""
# Phrases Herdr's copilot/codex/claude manifests match anywhere in recent output.
HERDR_TRIGGERS = ["esc to cancel", "esc cancel", "esc again to cancel", "esc interrupt", "enter to select",
                  "[y/n]", "yes (y)", "do you want to", "would you like to", "waiting for permission",
                  "bash command", "bash(", "tab to amend", "ctrl+e to explain"]


class ManagerWakeupSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-wake-test-"))
        self.fake = FakeHerdr()
        self.client = mod.HerdrClient(runner=self.fake.runner)
        self.state = self.tmp / "STATE.md"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def blocked_event(self) -> Any:
        tail = mod.extract_tail_excerpt(COPILOT_APPROVAL_DIALOG, status="blocked")
        return mod.WatchEvent("", "blocked", "worker", "w1:p3", "working", "blocked", tail_excerpt=tail)

    def test_blocked_digest_shows_question_without_herdr_trigger_phrases(self) -> None:
        digest = mod.format_event_digest([self.blocked_event()], self.state)
        self.assertIn("truncate -s 2 hello.txt", digest)
        self.assertIn("run this command?", digest)
        for phrase in HERDR_TRIGGERS:
            self.assertNotIn(phrase, digest.lower(), msg=phrase)

    def test_stale_working_manager_gets_wakeup_and_confirms_on_screen_change(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="working", state_change_seq=5)]
        idle_screen = "● Approved the command.\n~/repo  Session: 1 AIC used\n────\n❯\n────\n ← open sidebar · Interactive"
        self.fake.reads["manager"] = idle_screen
        gate = mod.NotifyGate()
        pending = [self.blocked_event()]
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0)[0])
        self.assertEqual(self.fake.prompts, [])
        ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=25.0)
        self.assertFalse(ok)
        self.assertIn("stale", reason)
        self.assertEqual(len(self.fake.prompts), 1)

        # Herdr keeps saying working with the same seq; a changed screen confirms delivery.
        self.fake.reads["manager"] = idle_screen.replace("~/repo", "● Reading STATE.md\n~/repo")
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=27.0)[0])
        self.assertEqual(pending, [])

    def test_prose_mentioning_working_does_not_block_override(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="working")]
        self.fake.reads["manager"] = ("● worker-hello is working on T-01; waiting for the watcher.\n"
                                      "~/repo\n────\n❯\n────\n ← open sidebar · Interactive")
        gate = mod.NotifyGate()
        pending = [self.blocked_event()]
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0)
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=25.0)
        self.assertEqual(len(self.fake.prompts), 1)

    def test_really_working_manager_is_not_interrupted(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="working")]
        self.fake.reads["manager"] = "● Running tests\n◉ Working · 4.0 KiB ctrl+c interrupt"
        gate = mod.NotifyGate()
        pending = [self.blocked_event()]
        for ts in (0.0, 30.0, 60.0):
            self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=ts)[0])
        self.assertEqual(self.fake.prompts, [])


class SpawnWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-spawn-test-"))
        self.orch_dir = self.tmp / ".orch"
        self.orch_dir.mkdir()
        self.fake = FakeHerdr()
        self.client = mod.HerdrClient(runner=self.fake.runner)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def spawn(self, *argv: str) -> int:
        args = mod.build_parser().parse_args(["spawn-worker", *argv, "--workspace", "w1", "--cwd", str(self.tmp),
                                              "--orch-dir", str(self.orch_dir), "--start-timeout", "1"])
        with mock.patch.object(mod.time, "sleep"), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return mod.cmd_spawn_worker(args, self.client)

    def test_agent_flags_for_effort_context_and_permissions(self) -> None:
        copilot, _ = mod.build_agent_args("copilot", "model-c", "high", "long", "full")
        self.assertEqual(copilot, ["--model", "model-c", "--reasoning-effort", "high",
                                   "--context", "long_context", "--allow-all"])
        with mock.patch.dict(os.environ):
            os.environ.pop(mod.CODEX_CATALOG_ENV, None)
            codex, _ = mod.build_agent_args("codex", "gpt-x", "xhigh", "long", "full")
        self.assertIn("model_reasoning_effort=xhigh", codex)
        self.assertIn("model_context_window=1000000", codex)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", codex)
        self.assertFalse(any(a.startswith("model_catalog_json=") for a in codex))
        catalog = self.tmp / "catalog.json"
        catalog.write_text("{}", encoding="utf-8")
        with mock.patch.dict(os.environ, {mod.CODEX_CATALOG_ENV: str(catalog)}):
            codex, _ = mod.build_agent_args("codex", "gpt-x", "high", "long", "full")
        self.assertIn(f"model_catalog_json={catalog}", codex)
        claude, notes = mod.build_agent_args("claude", "opus", "max", "long", "ask")
        self.assertEqual(claude, ["--model", "opus", "--effort", "max"])
        self.assertTrue(notes)

    def test_spawns_in_own_tab_accepts_trust_dialog_and_is_idempotent(self) -> None:
        self.fake.start_status = "blocked"
        self.fake.reads["worker-1"] = "│ Do you trust the files in this folder? │\n│ ❯ 1. Yes │\n│ esc to cancel │"
        self.assertEqual(self.spawn("worker-1", "--kind", "copilot", "--model", "model-c"), 0)
        tab = self.fake.tabs[0]
        self.assertEqual(tab[tab.index("--label") + 1], "worker-1")
        start = self.fake.started[0]
        self.assertIn("--allow-all", start)
        self.assertEqual(self.fake.keys, [["worker-1", "enter"]])
        self.assertEqual(json.loads((self.orch_dir / "workers.json").read_text())["worker-1"]["effort"], "high")

        self.assertEqual(self.spawn("worker-1", "--kind", "copilot"), 0)
        self.assertEqual(len(self.fake.tabs), 1)

    def test_unknown_startup_dialog_is_reported_not_answered(self) -> None:
        self.fake.start_status = "blocked"
        self.fake.reads["worker-2"] = "│ Allow this MCP server to access the network? │\n│ ❯ 1. Yes │"
        self.assertEqual(self.spawn("worker-2", "--kind", "codex"), 4)
        self.assertEqual(self.fake.keys, [])

    def test_failed_agent_start_closes_the_new_tab(self) -> None:
        self.fake.start_error = "agent_kind_unavailable"
        with self.assertRaises(mod.HerdrError):
            self.spawn("worker-3", "--kind", "claude")
        self.assertEqual(self.fake.closed, ["w1:p11"])  # the pane of the tab just created


class SelfClearTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-clear-test-"))
        self.orch_dir = (self.tmp / ".orch").resolve()
        self.orch_dir.mkdir(parents=True)
        self.fake = FakeHerdr()
        self.fake.agents = [make_agent("w1:p1", name="manager", status="working")]
        self.client = mod.HerdrClient(runner=self.fake.runner)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_request(self, **extra: Any) -> Path:
        path = self.orch_dir / mod.CLEAR_REQUEST
        path.write_text(json.dumps({"manager": "manager", "requested_at": time.time() - 10, **extra}), encoding="utf-8")
        return path

    def test_request_clear_requires_running_watcher(self) -> None:
        args = mod.build_parser().parse_args(["request-clear", "--orch-dir", str(self.orch_dir), "--manager", "manager"])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(mod.cmd_request_clear(args, self.client), 3)
            self.fake.panes["w1:p9"] = {"workspace_id": "w1", "procs": [{
                "argv": ["herdr-orch-watch", "watch", "--orch-dir", str(self.orch_dir), "--notify", "manager"], "cwd": "/"}]}
            (self.orch_dir / "watcher.json").write_text(json.dumps({"pane_id": "w1:p9"}), encoding="utf-8")
            self.assertEqual(mod.cmd_request_clear(args, self.client), 0)
        self.assertEqual(json.loads((self.orch_dir / mod.CLEAR_REQUEST).read_text())["manager"], "manager")

    def test_clear_waits_for_turn_end_then_clears_and_resumes(self) -> None:
        path = self.write_request()
        self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)[0], "waiting")
        self.assertEqual(self.fake.prompts, [])

        self.fake.agents[0]["agent_status"] = "idle"
        self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)[0], "done")
        self.assertEqual([t for t, _ in self.fake.prompts], ["manager", "manager"])
        self.assertEqual(self.fake.prompts[0][1], "/clear")
        self.assertIn(f"{(self.orch_dir / 'STATE.md').as_posix()}", self.fake.prompts[1][1])
        self.assertIn("--wait", self.fake.prompt_commands[1])
        self.assertFalse(path.exists())

    def test_stuck_clear_request_expires_so_wakeups_resume(self) -> None:
        path = self.orch_dir / mod.CLEAR_REQUEST
        path.write_text(json.dumps({"manager": "manager", "requested_at": time.time() - mod.CLEAR_REQUEST_TTL - 1}),
                        encoding="utf-8")
        state, _ = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "error")
        self.assertFalse(path.exists())
        self.assertEqual(self.fake.prompts, [])

    def test_failed_resume_is_retried_without_clearing_twice(self) -> None:
        self.fake.agents[0]["agent_status"] = "idle"
        path = self.write_request()
        self.fake.prompt_error = {"code": "agent_prompt_stalled", "message": "no activity"}
        self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)[0], "error")
        self.assertNotEqual(json.loads(path.read_text()).get("phase"), "cleared")  # /clear itself failed

        self.write_request(phase="cleared")
        self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)[0], "error")
        self.fake.prompt_error = None
        self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)[0], "done")
        self.assertEqual(len(self.fake.prompts), 1)
        self.assertNotEqual(self.fake.prompts[0][1], "/clear")

    def test_watch_adds_request_clear_hint_when_budget_reached(self) -> None:
        self.fake.agents[0].update(agent_status="idle", state_change_seq=10)
        self.fake.advance_on_prompt = True
        event = mod.WatchEvent("", "completed", "worker", "w1:p2", "working", "done")
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.side_effect = [[event]]
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--once", "--notify", "manager",
                                              "--clear-after", "1", "--timeout-sec", "2", "--quiet", "--no-log"])
        with mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.cmd_watch(args, self.client), 0)
        self.assertIn("request-clear", self.fake.prompts[0][1])

    def test_clear_relaunches_cli_when_state_md_model_differs_from_launch_argv(self) -> None:
        (self.orch_dir / "STATE.md").write_text(
            "## Panes\n"
            "| Name | Pane ID | Role | Kind / Model / Effort / Context | Status |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| manager | w1:p1 | orchestrator | copilot / gemini-4-hydrogen / - / default | active |\n",
            encoding="utf-8",
        )
        self.fake.agents[0].update(name=None, agent_status="idle")
        self.fake.panes["w1:p1"] = {"workspace_id": "w1", "procs": [{
            "pid": 59795,
            "argv": ["copilot", "--model", "gemini-4-carbon", "--context", "long_context",
                     "--reasoning-effort", "high", "--allow-all", "--add-dir", ".", "--resume=stale-uuid"],
            "cwd": "/",
        }]}
        path = self.write_request(manager="w1:p1")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertFalse(path.exists())
        self.assertEqual(self.fake.prompts[0], ("w1:p1", "/exit"))
        self.assertEqual(len(self.fake.started), 1)
        started_argv = self.fake.started[0]
        extra = started_argv[started_argv.index("--") + 1:]
        self.assertEqual(extra, ["--model", "gemini-4-hydrogen", "--reasoning-effort", "high", "--allow-all", "--add-dir", "."])
        self.assertIn("STATE.md", self.fake.prompts[1][1])

    def test_clear_falls_back_to_slash_model_when_process_argv_unavailable(self) -> None:
        (self.orch_dir / "STATE.md").write_text(
            "## Panes\n"
            "| Name | Pane ID | Role | Kind / Model / Effort / Context | Status |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| manager | w1:p1 | orchestrator | copilot / gemini-4-hydrogen / - / default | active |\n",
            encoding="utf-8",
        )
        self.fake.agents[0]["agent_status"] = "idle"
        path = self.write_request()
        state, _ = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done")
        self.assertFalse(path.exists())
        self.assertEqual([text for _, text in self.fake.prompts[:2]], ["/clear", "/model gemini-4-hydrogen"])
        self.assertIn("STATE.md", self.fake.prompts[2][1])

    def test_relaunch_only_preserves_session_and_rewrites_model_flag(self) -> None:
        (self.orch_dir / "STATE.md").write_text(
            "## Panes\n"
            "| Name | Pane ID | Role | Kind / Model / Effort / Context | Status |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| manager | w1:p1 | orchestrator | copilot / gemini-4-hydrogen / - / default | active |\n",
            encoding="utf-8",
        )
        self.fake.agents[0].update(name=None, agent_status="idle")
        self.fake.panes["w1:p1"] = {"workspace_id": "w1", "procs": [{
            "pid": 59795,
            "argv": ["copilot", "--model", "gemini-4-carbon", "--context", "long_context",
                     "--reasoning-effort", "high", "--allow-all", "--add-dir", ".", "--resume=old-id"],
            "cwd": "/",
        }]}
        self.fake.panes["w1:p9"] = {"workspace_id": "w1", "procs": [{
            "argv": ["herdr-orch-watch", "watch", "--orch-dir", str(self.orch_dir), "--notify", "w1:p1"], "cwd": "/"}]}
        (self.orch_dir / "watcher.json").write_text(json.dumps({"pane_id": "w1:p9"}), encoding="utf-8")
        args = mod.build_parser().parse_args([
            "request-clear", "--orch-dir", str(self.orch_dir), "--manager", "w1:p1",
            "--relaunch-only", "--resume-session", "318c0360-live",
        ])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(mod.cmd_request_clear(args, self.client), 0)
        req = json.loads((self.orch_dir / mod.CLEAR_REQUEST).read_text())
        req["requested_at"] = time.time() - 10
        (self.orch_dir / mod.CLEAR_REQUEST).write_text(json.dumps(req), encoding="utf-8")

        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertEqual(self.fake.prompts, [("w1:p1", "/exit")])
        started_argv = self.fake.started[0]
        extra = started_argv[started_argv.index("--") + 1:]
        self.assertEqual(
            extra,
            ["--model", "gemini-4-hydrogen", "--reasoning-effort", "high", "--allow-all", "--add-dir", ".", "--resume=318c0360-live"],
        )


class OrchWatchUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-watch-test-"))
        self.orch_dir = self.tmp / ".orch"
        (self.orch_dir / "reports").mkdir(parents=True)
        self.fake = FakeHerdr()
        self.client = mod.HerdrClient(runner=self.fake.runner)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_terminal_marker(self) -> None:
        m = mod.parse_terminal_marker("some log\nDONE T-01\n❯ \n")
        self.assertIsNotNone(m)
        self.assertEqual((m.kind, m.task_id), ("DONE", "T-01"))

        m2 = mod.parse_terminal_marker("DONE T-01\nmore work\nBLOCKED T-02: missing creds\n$")
        self.assertIsNotNone(m2)
        self.assertEqual((m2.kind, m2.task_id, m2.detail), ("BLOCKED", "T-02", "missing creds"))

        self.assertIsNone(mod.parse_terminal_marker("just normal output\n❯"))

    def test_parse_marker_with_tui_bullets_ignores_echoed_suffix(self) -> None:
        for line, expected in (
            ("• DONE T-01", ("DONE", "T-01", "")),
            ("● `DONE T-02`", ("DONE", "T-02", "")),
            ("⏺ **BLOCKED T-03: need creds**", ("BLOCKED", "T-03", "need creds")),
        ):
            m = mod.parse_terminal_marker(f"work\n{line}\n  gpt · ~/repo\n")
            self.assertIsNotNone(m, msg=line)
            self.assertEqual((m.kind, m.task_id, m.detail), expected)

        echoed = mod.build_worker_prompt("Do X", "T-04", self.orch_dir / "reports")
        self.assertIsNone(mod.parse_terminal_marker(echoed))

    def test_output_fingerprint_ignores_timers(self) -> None:
        a = mod.output_fingerprint("compiling foo\n• Working (12s • esc to interrupt)\n")
        b = mod.output_fingerprint("compiling foo\n• Working (1m 3s • esc to interrupt)\n")
        c = mod.output_fingerprint("compiling bar\n• Working (1m 3s • esc to interrupt)\n")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_real_output_progress_prevents_stall(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker-1", status="working", revision=1)]
        self.fake.reads["worker-1"] = "step 1\n◉ Working · 1.0 KiB ctrl+c interrupt"
        watcher = mod.OrchWatcher(self.client, self.orch_dir, stall_sec=60.0)
        self.assertEqual(watcher.poll_once(now=0.0), [])

        # herdr `revision` stays constant while output advances -> must not stall
        self.fake.reads["worker-1"] = "step 2\n◉ Working · 2.0 KiB ctrl+c interrupt"
        self.assertEqual(watcher.poll_once(now=40.0), [])
        self.assertEqual(watcher.poll_once(now=90.0), [])

        # Output frozen (only the timer line changes) -> stall after stall_sec since last progress
        self.fake.reads["worker-1"] = "step 2\n◉ Working · 9.9 KiB ctrl+c interrupt"
        self.assertEqual([e.kind for e in watcher.poll_once(now=101.0)], ["stalled"])

    def test_worker_completion_attaches_report_without_duplicate_event(self) -> None:
        self.fake.agents = [
            make_agent("w1:p1", name="manager", status="idle"),
            make_agent("w1:p2", name="worker-be", status="working", revision=10),
        ]
        watcher = mod.OrchWatcher(
            self.client, self.orch_dir, workspace="w1", exclude_targets=["manager"]
        )
        # Baseline poll: no events
        self.assertEqual(watcher.poll_once(now=100.0), [])

        # Worker finishes and writes report
        rep = self.orch_dir / "reports" / "T-01.md"
        rep.write_text(
            "# Report: T-01\n- Status: DONE\n\n## Summary\n- Implemented router retry logic\n",
            encoding="utf-8",
        )
        self.fake.reads["worker-be"] = "All tests green.\nDONE T-01\n❯"
        self.fake.agents[1] = make_agent(
            "w1:p2", name="worker-be", status="done", completion_seq=1, revision=15
        )

        events = watcher.poll_once(now=103.0)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev.kind, "completed")
        self.assertEqual(ev.target, "worker-be")
        self.assertIsNotNone(ev.marker)
        self.assertEqual(ev.marker.task_id, "T-01")
        self.assertIsNotNone(ev.report)
        self.assertEqual(ev.report.headline, "Implemented router retry logic")

        digest = mod.format_event_digest(events, self.orch_dir / "STATE.md")
        self.assertIn("COMPLETED worker-be", digest)
        self.assertIn("T-01.md", digest)
        # Self-contained: a Manager cleared with /clear can resume from the wakeup alone.
        self.assertIn(f"read {(self.orch_dir / 'STATE.md').as_posix()} first", digest)
        self.assertLessEqual(len(digest.splitlines()), 10)

    def test_blocked_and_stall_and_exit_events(self) -> None:
        self.fake.agents = [
            make_agent("w1:p2", name="worker-1", status="working", revision=1),
            make_agent("w1:p3", name="worker-2", status="blocked", revision=2),
        ]
        self.fake.reads["worker-2"] = "Allow tool call? [y/n]"
        self.fake.reads["worker-1"] = "still compiling..."
        watcher = mod.OrchWatcher(self.client, self.orch_dir, stall_sec=60.0)

        # Startup immediately reports already-blocked worker-2
        init_events = watcher.poll_once(now=0.0)
        self.assertEqual([e.kind for e in init_events], ["blocked"])
        self.assertEqual(init_events[0].target, "worker-2")

        # Stall worker-1 after 65s with unchanged terminal output
        stall_events = watcher.poll_once(now=65.0)
        self.assertEqual([e.kind for e in stall_events], ["stalled"])
        self.assertEqual(stall_events[0].target, "worker-1")

        # No repeat stall on next poll while revision stays same
        self.assertEqual(watcher.poll_once(now=70.0), [])

        # Worker-2 disappears
        self.fake.agents = [self.fake.agents[0]]
        exit_events = watcher.poll_once(now=75.0)
        self.assertEqual([e.kind for e in exit_events], ["exited"])
        self.assertEqual(exit_events[0].target, "worker-2")

    def test_report_updated_suppressed_while_worker_is_working(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker-1", status="working", revision=1)]
        watcher = mod.OrchWatcher(self.client, self.orch_dir)
        self.assertEqual(watcher.poll_once(now=0.0), [])

        rep = self.orch_dir / "reports" / "T-09.md"
        rep.write_text("# Report: T-09\n\n## Summary\n- Partial milestone saved\n", encoding="utf-8")

        events = watcher.poll_once(now=5.0)
        self.assertEqual(events, [])

    def test_try_notify_manager_queues_while_busy_then_delivers(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="working")]
        pending = [
            mod.WatchEvent(
                timestamp="2026-12-10T00:00:00Z",
                kind="completed",
                target="worker-1",
                pane_id="w1:p2",
                prev_status="working",
                status="done",
            )
        ]

        gate = mod.NotifyGate()
        ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=0)
        self.assertFalse(ok)
        self.assertIn("working", reason)
        self.assertEqual(len(pending), 1)
        self.assertEqual(self.fake.prompts, [])

        # Submission does not acknowledge until Herdr observes a state change.
        self.fake.agents[0]["agent_status"] = "idle"
        ok2, _ = mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=1)
        self.assertFalse(ok2)
        self.assertEqual(len(pending), 1)
        self.assertEqual(len(self.fake.prompts), 1)
        self.assertEqual(self.fake.prompts[0][0], "manager")
        self.assertIn("COMPLETED worker-1", self.fake.prompts[0][1])
        self.fake.agents[0]["state_change_seq"] = 1
        self.fake.agents[0]["agent_status"] = "working"
        ok3, _ = mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=2)
        self.assertTrue(ok3)
        self.assertEqual(pending, [])

    def test_cli_init_dispatch_resume_dry_run(self) -> None:
        orch = self.tmp / "proj_orch"
        rc = mod.main(["init", "--orch-dir", str(orch), "--goal", "Ship stateless manager"])
        self.assertEqual(rc, 0)
        state = (orch / "STATE.md").read_text(encoding="utf-8")
        self.assertIn("Ship stateless manager", state)

        # Idempotent without --force
        (orch / "STATE.md").write_text("custom content", encoding="utf-8")
        rc2 = mod.main(["init", "--orch-dir", str(orch), "--goal", "New goal"])
        self.assertEqual(rc2, 0)
        self.assertEqual((orch / "STATE.md").read_text(encoding="utf-8"), "custom content")

        # dispatch --dry-run and resume --dry-run succeed without invoking herdr
        rc3 = mod.main(
            ["dispatch", "worker-1", "--task", "T-05", "--prompt", "Fix bug", "--orch-dir", str(orch), "--dry-run"]
        )
        self.assertEqual(rc3, 0)
        rc4 = mod.main(["resume", "manager", "--orch-dir", str(orch), "--dry-run"])
        self.assertEqual(rc4, 0)

    def test_dispatch_uses_absolute_report_path(self) -> None:
        cwd = os.getcwd()
        out = io.StringIO()
        try:
            os.chdir(self.tmp)
            with contextlib.redirect_stdout(out):
                rc = mod.main(["dispatch", "worker-1", "--task", "T-07", "--prompt", "Fix", "--dry-run"])
        finally:
            os.chdir(cwd)
        self.assertEqual(rc, 0)
        expected = (self.tmp.resolve() / ".orch" / "reports" / "T-07.md").as_posix()
        self.assertIn(f"`{expected}`", out.getvalue())

    def test_install_and_uninstall_script_in_temp_home(self) -> None:
        fake_home = self.tmp / "fake_home"
        for d in (".copilot", ".codex", ".claude"):
            (fake_home / d).mkdir(parents=True)
        # Note: .cursor intentionally absent to verify conditional linking
        env = dict(os.environ, HOME=str(fake_home), PATH=f"{fake_home}/.local/bin:{os.environ.get('PATH', '')}")

        inst = subprocess.run(
            [str(REPO_ROOT / "install.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(inst.returncode, 0, msg=inst.stderr)

        bin_link = fake_home / ".local" / "bin" / "herdr-orch-watch"
        self.assertTrue(bin_link.is_symlink())
        self.assertEqual(bin_link.resolve(), SCRIPT_PATH.resolve())

        for rel in (
            ".agents/skills/orch-manager",
            ".copilot/skills/orch-manager",
            ".codex/skills/orch-manager",
            ".claude/skills/orch-manager",
        ):
            p = fake_home / rel
            self.assertTrue(p.is_symlink(), msg=f"missing symlink {rel}")
            self.assertTrue((p / "SKILL.md").is_file())
        self.assertFalse((fake_home / ".cursor").exists())

        # Verify installed CLI resolves to `herdr-orch-watch` in resume --dry-run
        res = subprocess.run(
            [str(bin_link), "resume", "manager", "--orch-dir", str(self.orch_dir), "--dry-run"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("herdr-orch-watch status --orch-dir", res.stdout)

        # Uninstall cleans only owned symlinks
        uninst = subprocess.run(
            [str(REPO_ROOT / "install.sh"), "--uninstall"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(uninst.returncode, 0, msg=uninst.stderr)
        self.assertFalse(bin_link.exists())
        self.assertFalse((fake_home / ".copilot/skills/orch-manager").exists())

    def test_real_chrome_fixtures_and_synthetic_claude(self) -> None:
        read = lambda name: (FIXTURES / name).read_text(encoding="utf-8")
        copilot_done = read("copilot-done.txt")
        codex_done = read("codex-done.txt")
        self.assertEqual(mod.parse_terminal_marker(copilot_done).task_id, "T-01")
        self.assertEqual(mod.parse_terminal_marker(codex_done).task_id, "T-02")
        self.assertNotIn("Session:", " ".join(mod.extract_tail_excerpt(copilot_done)))
        self.assertNotIn("Ask Codex", " ".join(mod.extract_tail_excerpt(codex_done)))
        blocked = read("copilot-blocked.txt")
        self.assertTrue(any("❯ 1. Yes" in line for line in mod.normalize_pane_text(blocked, "blocked")))
        self.assertTrue(any("❯ Accept" in line for line in mod.normalize_pane_text(read("claude-blocked.txt"), "blocked")))
        copilot = read("copilot-working.txt")
        self.assertEqual(mod.output_fingerprint(copilot), mod.output_fingerprint(copilot.replace("33s", "36s").replace("◉", "◎")))
        codex = read("codex-working.txt")
        self.assertNotIn("Ask Codex", " ".join(mod.extract_tail_excerpt(codex)))
        self.assertEqual(mod.output_fingerprint(codex), mod.output_fingerprint(
            codex.replace("• Working (12s", "◦ Working (15s")))
        claude = read("claude-working.txt")
        self.assertEqual(mod.output_fingerprint(claude), mod.output_fingerprint(claude.replace("1m 23s", "1m 26s").replace("✻", "✳")))
        self.assertNotEqual(mod.output_fingerprint("1 skipped"), mod.output_fingerprint("2 skipped"))
        self.assertNotEqual(mod.output_fingerprint("interrupt handler A"), mod.output_fingerprint("interrupt handler B"))

    def test_wrapped_codex_footer_and_scrollback_blocker_words(self) -> None:
        codex = (FIXTURES / "codex-done.txt").read_text(encoding="utf-8")
        codex = codex.replace("› Ask Codex to do anything", "› Explain this codebase")
        codex = codex.replace("  ← for agents · ? for shortcuts", "  ← for agents · ? for shortcuts\n  more footer chrome")
        codex = codex.replace("• Finished the task.", "› Previous user prompt\n• Checked esc to cancel text.\n• Finished the task.")
        self.assertEqual(mod.parse_terminal_marker(codex + "\n\n\n", "done").task_id, "T-02")
        self.assertNotIn("Explain this codebase", " ".join(mod.extract_tail_excerpt(codex + "\n\n", status="done")))
        copilot = (FIXTURES / "copilot-done.txt").read_text(encoding="utf-8")
        copilot = copilot.replace(" ● DONE T-01", " ● Checked [y/n] and esc to cancel handling.  ┃\n ● DONE T-01")
        copilot = "\n".join(
            " ~/project Run on: This computer ctrl+e change environment" if "Session:" in line else line
            for line in copilot.splitlines()
        ) + "\n"
        self.assertEqual(mod.parse_terminal_marker(copilot + "\n\n", "done").task_id, "T-01")
        self.assertNotIn("Run on:", " ".join(mod.normalize_pane_text(copilot, "done")))

    def test_read_agent_falls_back_to_visible_for_active_panes(self) -> None:
        self.fake.reads["worker"] = "• DONE T-01"
        for status in ("working", "blocked"):
            self.fake.agents = [make_agent("w1:p2", name="worker", status=status)]
            self.assertEqual(self.client.read_agent("w1:p2", lines=30), "• DONE T-01")

    def _dispatch(self, task: str = "T-01") -> None:
        args = mod.build_parser().parse_args([
            "dispatch", "worker", "--task", task, "--prompt", "Do work", "--orch-dir", str(self.orch_dir)
        ])
        self.assertEqual(mod.cmd_dispatch(args, self.client), 0)

    def test_dispatch_then_watch_race_and_durable_ack(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        task = mod.load_tasks(self.orch_dir)["T-01"]
        self.assertEqual(task["baseline_state_change_seq"], 10)
        self.assertIn("--wait", self.fake.prompt_commands[-1])
        self.assertIn("idle", self.fake.prompt_commands[-1])
        Path(task["report_path"]).write_text("# Report\n- Status: DONE\n## Summary\n- Fixed issue\n")
        self.fake.reads["worker"] = "• DONE T-01"
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=12, completion_seq=1)
        first = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"])
        events = first.poll_once(now=0)
        self.assertEqual([(ev.kind, ev.task_id) for ev in events], [("completed", "T-01")])
        self.assertEqual(first.poll_once(now=1), [])
        self.assertIsNone(mod.load_tasks(self.orch_dir)["T-01"]["acked_at"])
        mod.ack_task_events(self.orch_dir, events)
        self.assertIsNotNone(mod.load_tasks(self.orch_dir)["T-01"]["acked_at"])
        self.assertEqual(mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"]).poll_once(now=2), [])

    def test_tracked_report_waits_for_terminal_state_and_ignores_unrelated(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="working", state_change_seq=11)
        watcher = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"])
        self.assertEqual(watcher.poll_once(now=0), [])
        (self.orch_dir / "reports" / "T-01.md").write_text("- Status: DONE\n")
        (self.orch_dir / "reports" / "OTHER.md").write_text("unrelated\n")
        self.assertEqual(watcher.poll_once(now=1), [])
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=12, completion_seq=1)
        self.assertEqual([ev.kind for ev in watcher.poll_once(now=2)], ["completed"])

    def test_dispatched_pane_missing_before_first_poll_emits_exited(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        self.fake.agents = []
        watcher = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"])
        events = watcher.poll_once(now=0)
        self.assertEqual([(event.kind, event.task_id) for event in events], [("exited", "T-01")])
        self.assertEqual(mod.load_tasks(self.orch_dir)["T-01"]["state"], "exited")
        self.assertEqual(watcher.poll_once(now=1), [])

    def test_post_ack_pane_exit_is_not_suppressed(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        watcher = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"])
        watcher.poll_once(now=0)
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=12, completion_seq=1)
        done = watcher.poll_once(now=1)
        mod.ack_task_events(self.orch_dir, done)
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="idle", state_change_seq=13)
        watcher.poll_once(now=2)
        self.fake.agents = []
        events = watcher.poll_once(now=3)
        self.assertEqual([(event.kind, event.task_id) for event in events], [("exited", None)])

    def test_unacked_replay_does_not_duplicate_initial_done_event(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        def settle(tasks: dict[str, dict[str, Any]]) -> None:
            tasks["T-01"]["state"] = "completed"
        mod.mutate_tasks(self.orch_dir, settle)
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=12, completion_seq=1)
        watcher = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"], emit_initial_done=True)
        self.assertEqual([(event.kind, event.task_id) for event in watcher.poll_once(now=0)], [("completed", "T-01")])

    def test_tracked_stall_ignores_marker_from_previous_task(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch("T-02")
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="working", state_change_seq=11)
        self.fake.reads["worker"] = "• DONE T-01\n• Waiting for T-02"
        watcher = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"], stall_sec=60)
        watcher.poll_once(now=0)
        events = watcher.poll_once(now=60)
        self.assertEqual([event.kind for event in events], ["stalled"])
        self.assertIsNone(events[0].marker)

    def test_tracked_stale_marker_ui_block_and_final_block(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        self.fake.reads["worker"] = "• DONE OLD\n• Continuing T-01\n• No final marker"
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="blocked", state_change_seq=11)
        watcher = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"])
        self.assertEqual([ev.kind for ev in watcher.poll_once(now=0)], ["blocked"])
        self.assertEqual(mod.load_tasks(self.orch_dir)["T-01"]["state"], "dispatched")
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=12, completion_seq=1)
        events = watcher.poll_once(now=1)
        self.assertEqual([ev.kind for ev in events], ["completed"])
        self.assertIsNone(events[0].marker)
        self.assertIn("no marker/report", events[0].note)

    def test_final_blocked_marker_settles_tracked_task(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        self.fake.reads["worker"] = "⏺ **BLOCKED T-01: missing key**"
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=12, completion_seq=1)
        events = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"]).poll_once(now=0)
        self.assertEqual([ev.kind for ev in events], ["blocked"])
        self.assertEqual(mod.load_tasks(self.orch_dir)["T-01"]["state"], "blocked")

    def test_done_unknown_done_does_not_duplicate(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="done", completion_seq=100)]
        watcher = mod.OrchWatcher(self.client, self.orch_dir)
        self.assertEqual(watcher.poll_once(now=0), [])
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="unknown")
        self.assertEqual(watcher.poll_once(now=1), [])
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", completion_seq=100)
        self.assertEqual(watcher.poll_once(now=2), [])

    def test_freshly_started_worker_is_not_a_completion(self) -> None:
        # Seen live: a spawned codex worker goes unknown -> done(seq=N) while starting up.
        self.fake.agents = []
        watcher = mod.OrchWatcher(self.client, self.orch_dir)
        self.assertEqual(watcher.poll_once(now=0), [])
        self.fake.agents = [make_agent("w1:p2", name="worker", status="unknown")]
        self.assertEqual(watcher.poll_once(now=1), [])
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", completion_seq=7)
        self.assertEqual(watcher.poll_once(now=2), [])
        # A real later turn still completes.
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", completion_seq=8)
        self.assertEqual([ev.kind for ev in watcher.poll_once(now=3)], ["completed"])

    def test_stall_ignores_in_body_timer_and_forces_final_probe(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="working")]
        self.fake.reads["worker"] = "◉ Wait for review · 1s"
        watcher = mod.OrchWatcher(self.client, self.orch_dir, stall_sec=60, probe_sec=15)
        watcher.poll_once(now=0)
        self.fake.reads["worker"] = "◎ Wait for review · 60s"
        self.assertEqual([ev.kind for ev in watcher.poll_once(now=60)], ["stalled"])
        # A change after the last scheduled probe must be observed by the
        # forced probe at the stall boundary, before any alert is emitted.
        watcher = mod.OrchWatcher(self.client, self.orch_dir, stall_sec=60, probe_sec=15)
        self.fake.reads["worker"] = "initial output\n◉ Wait · 1s"
        self.assertEqual(watcher.poll_once(now=0), [])
        for ts in (16, 32, 48):
            self.assertEqual(watcher.poll_once(now=ts), [])
        self.fake.reads["worker"] = "substantive progress\n◎ Wait · 60s"
        self.assertEqual(watcher.poll_once(now=60), [])
        self.assertEqual([ev.kind for ev in watcher.poll_once(now=120)], ["stalled"])

    def test_prompt_validation_and_failed_dispatch_rollback(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle")]
        parser = mod.build_parser()
        def dispatch(*extra: str) -> int:
            args = parser.parse_args(["dispatch", "worker", "--task", "T-01", "--orch-dir", str(self.orch_dir), *extra])
            try:
                return mod.cmd_dispatch(args, self.client)
            except mod.HerdrError as exc:
                return exc.returncode
        self.assertEqual(dispatch("--prompt", "one", "--prompt-file", "other"), 2)
        self.assertEqual(dispatch("--prompt-file", str(self.tmp / "missing.txt")), 2)
        bad = parser.parse_args(["dispatch", "worker", "--task", "../bad", "--prompt", "x", "--orch-dir", str(self.orch_dir)])
        self.assertEqual(mod.cmd_dispatch(bad, self.client), 2)
        self.fake.agents[0]["agent_status"] = "blocked"
        self.assertEqual(dispatch("--prompt", "x"), 3)
        self.fake.agents[0]["agent_status"] = "idle"
        self.fake.prompt_error = {"code": "agent_prompt_stalled", "message": "no activity"}
        self.assertEqual(dispatch("--prompt", "x"), 4)
        self.assertNotIn("T-01", mod.load_tasks(self.orch_dir))
        with self.assertRaises(mod.HerdrError) as raised:
            self.client.prompt_agent("worker", "x" * (121 * 1024))
        self.assertEqual(raised.exception.code, "prompt_too_large")

    def test_notify_gate_coalescing_and_digest_cap(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=1)]
        pending = [mod.WatchEvent("", "completed", "worker", "p2", "working", "done")]
        gate = mod.NotifyGate()
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=0)[0])
        self.assertNotIn("--wait", self.fake.prompt_commands[-1])
        pending.append(mod.WatchEvent("", "completed", "other", "p3", "working", "done"))
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=3)[0])
        self.fake.agents[0]["state_change_seq"] = 2
        self.fake.agents[0]["agent_status"] = "working"
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=5)[0])
        self.assertEqual([event.target for event in pending], ["other"])
        self.fake.agents[0]["state_change_seq"] = 3
        self.fake.agents[0]["agent_status"] = "idle"
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=6)[0])
        self.fake.agents[0]["state_change_seq"] = 4
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=7)[0])
        events = [mod.WatchEvent("", "completed", f"w{i}", f"p{i}", "working", "done") for i in range(20)]
        self.assertLessEqual(len(mod.format_event_digest(events, self.orch_dir / "STATE.md").splitlines()), 13)
        self.assertIn("+10 more", mod.format_event_digest(events, self.orch_dir / "STATE.md"))
        coalesced: list[mod.WatchEvent] = []
        first_task = mod.WatchEvent("", "completed", "w0", "p0", "working", "done", task_id="T-01")
        mod.coalesce_events(coalesced, [first_task, mod.WatchEvent("", "completed", "w0", "p0", "working", "done", task_id="T-01")])
        self.assertEqual(len(coalesced), 1)
        mod.coalesce_events(coalesced, [mod.WatchEvent("", "completed", "w0", "p0", "working", "done", task_id="T-02")])
        self.assertEqual(len(coalesced), 2)
        self.assertEqual({event.task_id for event in coalesced}, {"T-01", "T-02"})

    def test_notify_error_backoff_recovers_and_stuck_warning_is_once(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=10)]
        pending = [mod.WatchEvent("", "completed", "worker", "p2", "working", "done")]
        gate = mod.NotifyGate()
        self.fake.prompt_error = {"code": "server_not_running", "message": "socket unavailable"}
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=0)[0])
        self.assertEqual((gate.next_retry_ts, gate.backoff_sec), (1, 2))
        self.assertEqual(len(self.fake.prompt_commands), 1)
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=0.5)[0])
        self.assertEqual(len(self.fake.prompt_commands), 1)
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=1)[0])
        self.assertEqual((gate.next_retry_ts, gate.backoff_sec), (3, 4))
        self.fake.prompt_error = None
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=3)[0])
        self.assertEqual(len(self.fake.prompt_commands), 3)
        self.assertEqual(len(pending), 1)
        warning = mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=19)
        self.assertIn("did not start", warning[1])
        self.assertEqual(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=20)[1], "")
        self.assertEqual(len(pending), 1)
        self.fake.agents[0]["state_change_seq"] = 11
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=21)[0])
        self.assertEqual(pending, [])

    def test_notify_timeout_error_has_bounded_uncertainty_window(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=10)]
        pending = [mod.WatchEvent("", "completed", "worker", "p2", "working", "done")]
        gate = mod.NotifyGate()
        self.fake.prompt_error = {"code": "timeout", "message": "CLI timed out"}
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=0)[0])
        self.fake.prompt_error = None
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=5)[0])
        self.assertEqual(len(self.fake.prompt_commands), 1)
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=16)[0])
        self.assertEqual(len(self.fake.prompt_commands), 2)

    def test_uncertain_notify_timeout_confirms_on_manager_activity_without_resend(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=10)]
        pending = [mod.WatchEvent("", "completed", "worker", "p2", "working", "done")]
        gate = mod.NotifyGate()
        self.fake.prompt_error = {"code": "timeout", "message": "CLI timed out"}
        self.assertFalse(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=0)[0])
        self.fake.prompt_error = None
        self.fake.agents[0]["state_change_seq"] = 11
        self.fake.agents[0]["agent_status"] = "working"
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending, self.orch_dir / "STATE.md", gate, now=0.5)[0])
        self.assertEqual(len(self.fake.prompt_commands), 1)
        self.assertEqual(pending, [])

    def test_quiet_watch_does_not_print_stuck_notification_warning(self) -> None:
        event = mod.WatchEvent("", "completed", "worker", "w1:p2", "working", "done")
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.side_effect = [[event]]
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--once",
                                              "--notify", "manager", "--timeout-sec", "0.05", "--quiet", "--no-log"])
        err = io.StringIO()
        with (mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher),
              mock.patch.object(mod, "try_notify_manager", return_value=(False, "manager did not start after notification")),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err)):
            self.assertEqual(mod.cmd_watch(args, self.client), 124)
        self.assertNotIn("did not start", err.getvalue())

    def test_watch_timeout_and_once_ignores_report_only(self) -> None:
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--timeout-sec", "0.05", "--interval", "2", "--no-log", "--quiet"])
        started = time.monotonic()
        self.assertEqual(mod.cmd_watch(args, self.client), 124)
        self.assertLess(time.monotonic() - started, 0.5)
        report = mod.WatchEvent("", "report_updated", "T-X", "-", None, "report")
        done = mod.WatchEvent("", "completed", "worker", "p2", "working", "done")
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.side_effect = [[], [report], [done]]
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--once", "--no-log", "--quiet", "--interval", "0"])
        with mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher), mock.patch.object(mod.time, "sleep"):
            self.assertEqual(mod.cmd_watch(args, self.client), 0)
        self.assertEqual(fake_watcher.poll_once.call_count, 3)

    def test_status_self_exclusion_and_explicit_workers_scope(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="self", status="idle"), make_agent("w1:p2", name="worker", status="idle")]
        parser = mod.build_parser()
        args = parser.parse_args(["status", "--orch-dir", str(self.orch_dir), "--json"])
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"}), contextlib.redirect_stdout(out):
            mod.cmd_status(args, self.client)
        self.assertEqual([a["name"] for a in json.loads(out.getvalue())["agents"]], ["worker"])
        args = parser.parse_args(["--session", "other", "status", "--workers", "self", "--json", "--orch-dir", str(self.orch_dir)])
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "wB"}), contextlib.redirect_stdout(out):
            mod.cmd_status(args, self.client)
        self.assertEqual([a["name"] for a in json.loads(out.getvalue())["agents"]], ["self"])

    def test_install_normalizes_name_and_uninstalls_stale_links(self) -> None:
        home = self.tmp / "home"
        (home / ".copilot/skills").mkdir(parents=True)
        (home / ".local/bin").mkdir(parents=True)
        env = dict(os.environ, HOME=str(home))
        installer = str(REPO_ROOT / "install.sh")
        foreign = home / ".local/bin/herdr-orch-watch"
        foreign_target = str(self.tmp / "foreign-herdr-watch")
        foreign.symlink_to(foreign_target)
        result = subprocess.run([installer, "./skills/orch-manager/"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(foreign), foreign_target)
        self.assertFalse((REPO_ROOT / "skills/orch-manager/orch-manager").exists())
        stale = home / ".local/bin/old-helper"
        stale.symlink_to(REPO_ROOT / "skills/orch-manager/scripts/removed.py")
        result = subprocess.run([installer, "--uninstall", "orch-manager"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(stale.is_symlink())
        self.assertFalse((home / ".copilot/skills/orch-manager").is_symlink())
        self.assertTrue(foreign.is_symlink())

    def test_tracked_exit_replays_until_acknowledged(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="working", state_change_seq=11)
        watcher = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"])
        watcher.poll_once(now=0)
        self.fake.agents = []
        first = watcher.poll_once(now=1)
        self.assertEqual([(event.kind, event.task_id) for event in first], [("exited", "T-01")])
        self.assertEqual(mod.load_tasks(self.orch_dir)["T-01"]["state"], "exited")
        replay = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"]).poll_once(now=2)
        self.assertEqual([(event.kind, event.task_id) for event in replay], [("exited", "T-01")])
        mod.ack_task_events(self.orch_dir, replay)
        self.assertEqual(mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"]).poll_once(now=3), [])

    def test_redispatch_supersedes_and_old_ack_cannot_ack_new_assignment(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch("T-01")
        first_at = mod.load_tasks(self.orch_dir)["T-01"]["dispatched_at"]
        self._dispatch("T-02")
        self.assertEqual(mod.load_tasks(self.orch_dir)["T-01"]["state"], "superseded")
        self.assertEqual(mod.load_tasks(self.orch_dir)["T-02"]["state"], "dispatched")
        old_event = mod.WatchEvent("", "completed", "worker", "w1:p2", "working", "done",
                                   task_id="T-01", task_dispatched_at=first_at)
        self._dispatch("T-01")
        mod.ack_task_events(self.orch_dir, [old_event])
        current = mod.load_tasks(self.orch_dir)["T-01"]
        self.assertEqual(current["state"], "dispatched")
        self.assertIsNone(current["acked_at"])

    def test_same_watcher_detects_repeated_task_id_after_ack(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        watcher = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"])
        watcher.poll_once(now=0)
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=12, completion_seq=1)
        first = watcher.poll_once(now=1)
        self.assertEqual([event.kind for event in first], ["completed"])
        mod.ack_task_events(self.orch_dir, first)
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="idle", state_change_seq=13)
        watcher.poll_once(now=2)
        self._dispatch()
        self.assertEqual(watcher.poll_once(now=3), [])
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=15, completion_seq=2)
        self.assertEqual([event.kind for event in watcher.poll_once(now=4)], ["completed"])

    def test_report_summary_markdown_variants(self) -> None:
        path = self.orch_dir / "reports/T-01.md"
        path.write_text("# Report\n- **Status**: BLOCKED (need key)\n### Summary\n1. Waiting for access\n")
        summary = mod.summarize_report_file(path)
        self.assertTrue(summary.status_line.startswith("BLOCKED"))
        self.assertEqual(summary.headline, "Waiting for access")

    def test_resume_in_pane_commands_omit_session_and_machine(self) -> None:
        # The Manager's pane env already targets its session; --session would drop workspace scoping.
        parser = mod.build_parser()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            args = parser.parse_args(["--session", "isolated", "resume", "manager", "--orch-dir", str(self.orch_dir), "--dry-run"])
            self.assertEqual(mod.cmd_resume(args, self.client), 0)
        self.assertIn(f"status --orch-dir {self.orch_dir}", out.getvalue())
        self.assertNotIn("--session", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            args = parser.parse_args(["--machine", "remote", "resume", "manager", "--orch-dir", str(self.orch_dir), "--dry-run"])
            self.assertEqual(mod.cmd_resume(args, self.client), 0)
        self.assertNotIn("--machine", out.getvalue())
        with self.assertRaises(SystemExit):
            parser.parse_args(["--session", "x", "--machine", "y", "status"])

    def test_notify_timeout_keeps_task_unacknowledged(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle")]
        dispatched_at = time.time()
        def record(tasks: dict[str, dict[str, Any]]) -> None:
            tasks["T-01"] = {"worker": "worker", "pane_id": "w1:p2", "dispatched_at": dispatched_at,
                             "report_path": str(self.orch_dir / "reports/T-01.md"),
                             "state": "completed", "acked_at": None}
        mod.mutate_tasks(self.orch_dir, record)
        event = mod.WatchEvent("", "completed", "worker", "w1:p2", "working", "done",
                               task_id="T-01", task_dispatched_at=dispatched_at)
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.side_effect = [[event], []]
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--once", "--notify", "manager", "--timeout-sec", "0.05", "--interval", "2", "--quiet", "--no-log"])
        with mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.cmd_watch(args, self.client), 124)
        self.assertEqual(len(self.fake.prompts), 1)
        self.assertIsNone(mod.load_tasks(self.orch_dir)["T-01"]["acked_at"])

    def test_watch_notify_acks_only_after_confirmed_manager_start(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=10)]
        self.fake.advance_on_prompt = True
        dispatched_at = time.time()
        def record(tasks: dict[str, dict[str, Any]]) -> None:
            tasks["T-01"] = {"worker": "worker", "pane_id": "w1:p2", "dispatched_at": dispatched_at,
                             "report_path": str(self.orch_dir / "reports/T-01.md"),
                             "state": "completed", "acked_at": None}
        mod.mutate_tasks(self.orch_dir, record)
        event = mod.WatchEvent("", "completed", "worker", "w1:p2", "working", "done",
                               task_id="T-01", task_dispatched_at=dispatched_at)
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.side_effect = [[event]]
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--once", "--notify", "manager", "--timeout-sec", "1", "--interval", "0", "--quiet", "--no-log"])
        with mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.cmd_watch(args, self.client), 0)
        self.assertEqual(fake_watcher.poll_once.call_count, 1)
        self.assertEqual(len(self.fake.prompts), 1)
        self.assertIsNotNone(mod.load_tasks(self.orch_dir)["T-01"]["acked_at"])

    def test_watch_notify_confirmation_not_delayed_by_long_interval(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=10)]
        self.fake.advance_on_prompt = True
        event = mod.WatchEvent("", "completed", "worker", "w1:p2", "working", "done")
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.side_effect = [[event]]
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--once", "--notify", "manager",
                                              "--timeout-sec", "2", "--interval", "30", "--quiet", "--no-log"])
        with mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.cmd_watch(args, self.client), 0)
        self.assertEqual(len(self.fake.prompts), 1)

    def test_once_success_precedes_deadline_after_confirmed_delivery(self) -> None:
        event = mod.WatchEvent("", "completed", "worker", "w1:p2", "working", "done")
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.side_effect = [[event]]
        clock = [0.0]
        attempts = [0]
        def notify(_client: Any, _target: str, pending: list[Any], _state: Path, _gate: Any) -> tuple[bool, str]:
            attempts[0] += 1
            if attempts[0] == 1:
                return False, "submitted"
            pending.clear()
            clock[0] = 2.0  # deadline elapsed during confirmation
            return True, "confirmed manager activity"
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--once",
                                              "--notify", "manager", "--timeout-sec", "1", "--no-log", "--quiet"])
        with (mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher),
              mock.patch.object(mod, "try_notify_manager", side_effect=notify),
              mock.patch.object(mod.time, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(mod.threading.Event, "wait", return_value=False),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(mod.cmd_watch(args, self.client), 0)

    def test_machine_without_mounted_orch_dir_does_not_create_files(self) -> None:
        absent = self.tmp / "absent"
        args = mod.build_parser().parse_args(["--machine", "remote", "watch", "--orch-dir", str(absent),
                                              "--timeout-sec", "0.05", "--no-log", "--quiet"])
        self.assertEqual(mod.cmd_watch(args, self.client), 124)
        event = mod.WatchEvent("", "blocked", "worker", "w1:p2", "working", "blocked")
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.return_value = [event]
        args = mod.build_parser().parse_args(["--machine", "remote", "watch", "--orch-dir", str(absent),
                                              "--once", "--quiet"])
        with mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.cmd_watch(args, self.client), 0)
        self.assertFalse(absent.exists())

    def test_installer_duplicate_cli_preflight_and_named_stale_skill(self) -> None:
        repo = self.tmp / "repo"
        (repo / "skills/a/scripts").mkdir(parents=True)
        (repo / "skills/b/scripts").mkdir(parents=True)
        shutil.copy(REPO_ROOT / "install.sh", repo / "install.sh")
        for skill in ("a", "b"):
            (repo / f"skills/{skill}/SKILL.md").write_text("---\nname: x\n---\n")
            script = repo / f"skills/{skill}/scripts/same.py"
            script.write_text("#!/usr/bin/env python3\n")
            script.chmod(0o755)
        home = self.tmp / "home"
        (home / ".local/bin").mkdir(parents=True)
        env = dict(os.environ, HOME=str(home))
        result = subprocess.run([str(repo / "install.sh"), "--dry-run", "a", "b"], env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("duplicate CLI", result.stderr)
        old = home / ".local/bin/old"
        old.symlink_to(repo / "skills/deleted/scripts/old.py")
        result = subprocess.run([str(repo / "install.sh"), "--uninstall", "deleted"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.is_symlink())
        result = subprocess.run([str(repo / "install.sh"), "--uninstall", "."], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        (repo / "skills/foo..bar").mkdir()
        (repo / "skills/foo..bar/SKILL.md").write_text("---\nname: foo..bar\n---\n")
        result = subprocess.run([str(repo / "install.sh"), "--dry-run", "foo..bar"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_watch_once_replays_fast_tracked_completion_and_acks(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        self._dispatch()
        self.fake.reads["worker"] = "• DONE T-01"
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=12, completion_seq=1)
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--workers", "worker", "--once", "--no-log", "--quiet", "--timeout-sec", "1"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.cmd_watch(args, self.client), 0)
        self.assertIsNotNone(mod.load_tasks(self.orch_dir)["T-01"]["acked_at"])
        args.timeout_sec = 0.05
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.cmd_watch(args, self.client), 124)

    def test_report_status_blocks_and_old_report_is_not_reused(self) -> None:
        self.fake.agents = [make_agent("w1:p2", name="worker", status="idle", state_change_seq=10)]
        report = self.orch_dir / "reports/T-01.md"
        report.write_text("- Status: DONE\n")
        self._dispatch()
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=12, completion_seq=1)
        event = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"]).poll_once(now=0)[0]
        self.assertEqual(event.kind, "completed")
        self.assertIsNone(event.report)
        self.assertIn("no marker/report", event.note)
        self.fake.agents[0]["agent_status"] = "idle"
        self._dispatch()
        report.write_text("- **Status**: BLOCKED (access needed)\n### Summary\n* Waiting\n")
        self.fake.agents[0] = make_agent("w1:p2", name="worker", status="done", state_change_seq=14, completion_seq=2)
        event = mod.OrchWatcher(self.client, self.orch_dir, workers=["worker"]).poll_once(now=1)[0]
        self.assertEqual(event.kind, "blocked")
        self.assertEqual(event.report.headline, "Waiting")

    def test_untracked_report_update_and_max_events(self) -> None:
        watcher = mod.OrchWatcher(self.client, self.orch_dir)
        self.assertEqual(watcher.poll_once(now=0), [])
        (self.orch_dir / "reports/UNTRACKED.md").write_text("# Report\n")
        self.assertEqual([event.kind for event in watcher.poll_once(now=1)], ["report_updated"])
        event = mod.WatchEvent("", "report_updated", "UNTRACKED", "-", None, "report")
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.side_effect = [[event]]
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--max-events", "1", "--no-log", "--quiet"])
        with mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.cmd_watch(args, self.client), 0)
        self.assertEqual(fake_watcher.poll_once.call_count, 1)

    def test_marker_rejects_placeholders_and_accepts_colon_detail(self) -> None:
        self.assertIsNone(mod.parse_terminal_marker("● BLOCKED T-01: <reason>"))
        self.assertIsNone(mod.parse_terminal_marker("● DONE <TASK_ID>"))
        marker = mod.parse_terminal_marker("● DONE T-01: all green   ┃")
        self.assertEqual((marker.kind, marker.task_id, marker.detail), ("DONE", "T-01", "all green"))

    def test_signal_interrupts_long_poll_interval(self) -> None:
        fake = self.tmp / "fake-herdr"
        fake.write_text("#!/usr/bin/env python3\nprint('{\"result\":{\"agents\":[]}}')\n")
        fake.chmod(0o755)
        cmd = [sys.executable, str(SCRIPT_PATH), "--herdr-bin", str(fake), "watch",
               "--orch-dir", str(self.orch_dir), "--no-log", "--interval", "10"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertIn("watching", proc.stderr.readline())
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=2)
            self.assertEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)


class IsolatedHerdrIntegrationTest(unittest.TestCase):
    """Runs against a temporary named Herdr session; never touches default session."""

    @unittest.skipUnless(shutil.which("herdr"), "herdr binary not available")
    def test_status_against_isolated_named_session(self) -> None:
        session = f"orch-test-{os.getpid()}"
        srv = subprocess.Popen(
            ["herdr", "--session", session, "server"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            # Wait briefly for the isolated server socket to come up
            ready = False
            for _ in range(30):
                probe = subprocess.run(
                    ["herdr", "--session", session, "agent", "list"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if probe.returncode == 0:
                    ready = True
                    break
                time.sleep(0.2)
            self.assertTrue(ready, "isolated herdr server did not become ready")

            proc = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--session", session, "status", "--all-workspaces", "--json"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertIn("agents", parsed)
            self.assertIn("reports", parsed)
        finally:
            subprocess.run(
                ["herdr", "session", "stop", session],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            try:
                srv.wait(timeout=5)
            except subprocess.TimeoutExpired:
                srv.kill()
                srv.wait(timeout=5)
            subprocess.run(
                ["herdr", "session", "delete", session],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
