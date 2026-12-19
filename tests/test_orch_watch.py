#!/usr/bin/env python3
"""Unit and isolated-session smoke tests for scripts/herdr-orch-watch.py."""

from __future__ import annotations

import concurrent.futures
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
import threading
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
        self.start_errors: list[str] = []
        self.strict_names = False
        self.keep_idle_on_exit = False
        self.on_start_agent: Any = None
        self.on_prompt: Any = None
        self.on_send_keys: Any = None
        self.read_queue: dict[str, list[str]] = {}
        self.sent_texts: list[tuple[str, str]] = []
        self.send_text_error: str = ""
        self.send_keys_error: str = ""
        self.notifications: list[list[str]] = []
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
        if op == "send-text":
            pid, text = args[2], args[3]
            if self.send_text_error:
                err = {"error": {"code": self.send_text_error, "message": self.send_text_error}}
                return subprocess.CompletedProcess(cmd, 1, "", json.dumps(err))
            self.sent_texts.append((pid, text))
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
            for key in (target, name):
                q = self.read_queue.get(key)
                if q:
                    return subprocess.CompletedProcess(cmd, 0, q.pop(0), "")
            return subprocess.CompletedProcess(cmd, 0, self.reads.get(target, self.reads.get(name, "")), "")

        if args[:2] == ["agent", "prompt"]:
            self.prompt_commands.append(args)
            target, text = args[2], args[3]
            if self.on_prompt is not None:
                self.on_prompt(target, text)
            if self.prompt_error:
                return subprocess.CompletedProcess(cmd, 1, "", json.dumps({"error": self.prompt_error}))
            self.prompts.append((target, text))
            agent = next((a for a in self.agents if a["pane_id"] == target or a.get("name") == target), None)
            if text == "/exit" and agent:
                pid = agent["pane_id"]
                if self.keep_idle_on_exit:
                    agent["agent_status"] = "idle"
                else:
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
            if self.on_start_agent is not None:
                self.on_start_agent(args)
            err_code = self.start_errors.pop(0) if self.start_errors else self.start_error
            if err_code:
                return subprocess.CompletedProcess(cmd, 1, "", json.dumps({"error": {"code": err_code, "message": err_code}}))
            name, pane = args[2], args[args.index("--pane") + 1]
            if self.strict_names:
                if not mod.AGENT_NAME_RE.fullmatch(name):
                    err = {"code": "invalid_agent_name",
                           "message": "agent name must start with a lowercase letter and contain only lowercase letters, digits, '-' or '_' (1-32 characters)"}
                    return subprocess.CompletedProcess(cmd, 1, "", json.dumps({"error": err}))
                if any(a.get("name") == name for a in self.agents):
                    err = {"code": "agent_name_taken", "message": f"agent name {name} is already used"}
                    return subprocess.CompletedProcess(cmd, 1, "", json.dumps({"error": err}))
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
            if self.send_keys_error:
                err = {"error": {"code": self.send_keys_error, "message": self.send_keys_error}}
                return subprocess.CompletedProcess(cmd, 1, "", json.dumps(err))
            if self.on_send_keys is not None:
                self.on_send_keys(args[2], args[3:])
            agent = next(a for a in self.agents if a.get("name") == args[2] or a["pane_id"] == args[2])
            if agent["agent_status"] == "blocked":
                agent["agent_status"] = "idle"
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"type": "ok"}}), "")

        if args[:2] == ["notification", "show"]:
            self.notifications.append(args[2:])
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"type": "notification_show", "shown": True}}), "")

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
# Copilot CLI 1.0.128 confirmation shown by /clear while /every, /after or manage_schedule prompts are active.
COPILOT_CANCEL_SCHEDULES_DIALOG = """ ● Previous reply.
╭──────────────────────────────────────────────╮
│ Cancel active schedules?                     │
│                                              │
│ This will cancel 2 active schedules.         │
│                                              │
│ ❯ 1. Yes, clear and cancel schedules         │
│   2. Cancel (Esc)                            │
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


COPILOT_ENV_MODAL = (
    " Select environment\n"
    " ❯ This computer\n"
    "   GitHub Cloud\n"
    " ↑/↓ navigate · enter select · ctrl+o manage environments · esc cancel\n"
)


def _copilot_screen(body: str) -> str:
    return (
        " ● Previous reply.\n"
        " ~/repo [⎇ main]  Run on: This computer ctrl+e change environment  Session: 1 AIC used\n"
        "────────────────────────────────────────\n"
        f"❯ {body}\n"
        "────────────────────────────────────────\n"
        " ← open sidebar · Interactive · Allow All\n"
    )


def _claude_screen(body: str, *, boxed: bool = False) -> str:
    if boxed:
        return (
            "╭──────────────────────────────────────╮\n"
            f"│ > {body:<34} │\n"
            "╰──────────────────────────────────────╯\n"
            "  ? for shortcuts\n"
        )
    return (
        "────────────────────────────────────────\n"
        f"❯ {body}\n"
        "────────────────────────────────────────\n"
        "  ⏵⏵ bypass permissions on · ? for shortcuts\n"
    )


def _codex_screen(body: str) -> str:
    return (
        "• Finished the task.\n\n"
        f"› {body}\n"
        "  GPT-6-Sol high Fast · ~/project · Review\n"
        "  ← for agents · ? for shortcuts\n"
    )


class UserTypingGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch-typing-test-"))
        self.orch_dir = (self.tmp / ".orch").resolve()
        self.orch_dir.mkdir(parents=True)
        self.state = self.orch_dir / "STATE.md"
        self.fake = FakeHerdr()
        self.client = mod.HerdrClient(runner=self.fake.runner)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def done_event(self, task_id: str = "T-01") -> Any:
        return mod.WatchEvent("", "completed", "worker-1", "w1:p2", "working", "done", task_id=task_id)

    def test_placeholders_and_ghost_suggestions_count_as_empty_across_clis(self) -> None:
        cases = [
            ("copilot", (FIXTURES / "copilot-done.txt").read_text(encoding="utf-8")),
            ("copilot", _copilot_screen("Type @ to mention files, # for issues/PRs, / for commands, or ? for shortcuts")),
            ("copilot", _copilot_screen("\x1b[2mRun the unit tests\x1b[0m")),
            ("copilot", _copilot_screen("\x1b[7mT\x1b[27m\x1b[2mype @ to mention files\x1b[0m")),
            ("claude", _claude_screen('Try "fix typecheck errors"')),
            ("claude", _claude_screen("", boxed=True)),
            ("claude", _claude_screen("\x1b[7mR\x1b[27m\x1b[2mun tests  ↵ send\x1b[0m")),
            ("claude", _claude_screen("\x1b[90mcommit these changes\x1b[0m")),
            ("codex", (FIXTURES / "codex-done.txt").read_text(encoding="utf-8")),
            ("codex", _codex_screen("Explain this codebase")),
            ("codex", _codex_screen("\x1b[2mRefactor the retry loop in watch.py\x1b[0m")),
            ("codex", _codex_screen("\x1b[7mA\x1b[27m\x1b[38;5;244msk custom repo question\x1b[0m")),
        ]
        for kind, screen in cases:
            with self.subTest(kind=kind, sample=screen[:60]):
                cs = mod.extract_composer_state(screen, kind=kind)
                self.assertTrue(cs.found)
                self.assertFalse(cs.has_text, msg=f"false positive on placeholder: {cs}")
                self.assertEqual(cs.fingerprint, "composer:empty")

        # Rotating Codex placeholders across Read 1 -> Read 2 must deliver immediately (zero false deferral).
        self.fake.agents = [make_agent("w1:p1", name="manager", kind="codex", status="idle")]
        self.fake.read_queue["manager"] = [
            _codex_screen("\x1b[2mExplain this codebase\x1b[0m"),
            _codex_screen("\x1b[2mSummarize recent commits\x1b[0m"),
        ]
        pending = [self.done_event()]
        gate = mod.NotifyGate()
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0)
        self.assertEqual(len(self.fake.prompts), 1)

        # Real user drafts (including single char under cursor and inline ghost completion) must be non-empty.
        non_empty_cases = [
            ("copilot", _copilot_screen("fix ")),
            ("copilot", _copilot_screen("fix \x1b[2mthe bug\x1b[0m")),
            ("copilot", _copilot_screen("\x1b[7ma\x1b[27m")),
            ("claude", _claude_screen("check T-28", boxed=True)),
            ("claude", _claude_screen('Try "half-typed')),
            ("codex", _codex_screen("Ask Codex")),
            ("codex", _codex_screen("first line\n  second line")),
        ]
        for kind, screen in non_empty_cases:
            with self.subTest(non_empty=kind, sample=screen[:60]):
                cs = mod.extract_composer_state(screen, kind=kind)
                self.assertTrue(cs.found)
                self.assertTrue(cs.has_text, msg=f"missed real user draft: {cs}")

    def test_empty_stable_input_delivers_immediately(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=1)]
        self.fake.reads["manager"] = _copilot_screen("")
        gate = mod.NotifyGate()
        pending = [self.done_event()]
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=1.0)
        self.assertEqual(len(self.fake.prompts), 1)
        self.assertIn("COMPLETED worker-1", self.fake.prompts[0][1])

    def test_non_empty_and_actively_typing_user_never_interrupted_then_delivers(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=1)]
        gate = mod.NotifyGate()
        pending = [self.done_event()]

        # User keeps typing across 400s (> draft_idle_sec=10s): draft changes every check -> never stashed/interrupted!
        for step, ts in enumerate((0.0, 2.0, 6.0, 12.0, 20.0, 30.0)):
            self.fake.reads["manager"] = _copilot_screen(f"draft part {step}")
            ok, _reason = mod.try_notify_manager(
                self.client, "manager", pending, self.state, gate, now=ts, quiet_sec=2.0, draft_idle_sec=10.0,
            )
            self.assertFalse(ok)
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(len(pending), 1)

        # User clears their draft at t=40: still defers during quiet_sec=2.0.
        self.fake.reads["manager"] = _copilot_screen("")
        ok, reason = mod.try_notify_manager(
            self.client, "manager", pending, self.state, gate, now=40.0, quiet_sec=2.0, draft_idle_sec=10.0,
        )
        self.assertFalse(ok)
        self.assertIn("quiet period", reason)
        self.assertEqual(self.fake.prompts, [])

        # Once quiet period passes (t=42.5) with empty stable box, queued wakeup is delivered and confirmed.
        mod.try_notify_manager(
            self.client, "manager", pending, self.state, gate, now=42.5, quiet_sec=2.0, draft_idle_sec=10.0,
        )
        self.assertEqual(len(self.fake.prompts), 1)
        self.fake.agents[0]["state_change_seq"] = 2
        self.fake.agents[0]["agent_status"] = "working"
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=43.0)[0])
        self.assertEqual(pending, [])

    def test_changing_input_during_pre_send_recheck_defers(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle")]
        # Read 1 sees empty composer; Read 2 (right before send) sees user just started typing.
        self.fake.read_queue["manager"] = [_copilot_screen(""), _copilot_screen("w")]
        gate = mod.NotifyGate()
        pending = [self.done_event()]
        ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0)
        self.assertFalse(ok)
        self.assertIn("started typing", reason)
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(len(pending), 1)

    def _install_copilot_clear_handler(self, target: str = "manager") -> None:
        def handle(_t: str, keys: list[str]) -> None:
            agent = next(a for a in self.fake.agents if a.get("name") == target or a["pane_id"] == target)
            if "ctrl+e" in keys:
                # Real Copilot CLI 1.0.127: ctrl+e opens the change-environment modal and swallows later keys.
                agent["agent_status"] = "blocked"
                self.fake.reads[target] = COPILOT_ENV_MODAL
                return
            if agent["agent_status"] == "idle" and ("ctrl+k" in keys or "ctrl+u" in keys):
                self.fake.reads[target] = _copilot_screen("")
        self.fake.on_send_keys = handle

    def test_abandoned_draft_stashed_delivered_and_restored_without_enter(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=1)]
        draft_text = "please inspect T-28 logs carefully"
        self.fake.reads["manager"] = _copilot_screen(draft_text)
        self._install_copilot_clear_handler("manager")
        gate = mod.NotifyGate()
        pending = [self.done_event()]

        # t=0: first observation of draft -> defers.
        ok, _ = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0, draft_idle_sec=300.0)
        self.assertFalse(ok)
        self.assertEqual(self.fake.prompts, [])

        # t=100: still below 300s -> defers, does not stash or clear.
        ok, _ = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=100.0, draft_idle_sec=300.0)
        self.assertFalse(ok)
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(self.fake.keys, [])

        # t=305: unchanged >= 300s -> saves exact draft, clears with ctrl+a/ctrl+k (never ctrl+e), verifies empty, delivers.
        ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=305.0, draft_idle_sec=300.0)
        self.assertFalse(ok)
        self.assertIn("stashed idle draft", reason)
        self.assertEqual(self.fake.keys, [["manager", "ctrl+a", "ctrl+k"]])
        self.assertNotIn("ctrl+e", [k for call in self.fake.keys for k in call])
        self.assertEqual(len(self.fake.prompts), 1)
        draft_files = list((self.orch_dir / "drafts").glob("*.txt"))
        self.assertEqual(len(draft_files), 1)
        self.assertEqual(draft_files[0].read_text(encoding="utf-8"), draft_text)
        self.assertIn(draft_files[0].as_posix(), self.fake.prompts[0][1])
        self.assertIn("will be restored", self.fake.prompts[0][1])
        self.assertIsNotNone(gate.input_guard.stashed_draft)

        # Manager works on wakeup and confirms delivery.
        self.fake.agents[0].update(agent_status="working", state_change_seq=2)
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=306.0)[0])
        self.assertEqual(pending, [])

        # While manager is still working, restore does not fire.
        self.assertEqual(mod.try_restore_stashed_draft(self.client, gate.input_guard), (False, ""))
        self.assertEqual(self.fake.sent_texts, [])

        # Manager returns to idle with empty box -> draft is typed back via pane send-text WITHOUT Enter.
        self.fake.agents[0]["agent_status"] = "idle"
        restored, msg = mod.try_restore_stashed_draft(self.client, gate.input_guard)
        self.assertTrue(restored, msg)
        self.assertEqual(self.fake.sent_texts, [("w1:p1", draft_text)])
        self.assertEqual(len(self.fake.prompts), 1)  # no Enter / prompt submission on restore
        self.assertIsNone(gate.input_guard.stashed_draft)

    def test_multiline_abandoned_draft_restores_with_ctrl_j_never_raw_newline(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", kind="codex", status="idle", state_change_seq=1)]
        self.fake.reads["manager"] = _codex_screen("line one\n  line two")
        self.fake.on_send_keys = lambda _t, keys: (
            self.fake.reads.__setitem__("manager", _codex_screen(""))
            if "ctrl+k" in keys else None
        )
        gate = mod.NotifyGate()
        pending = [self.done_event()]
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0, draft_idle_sec=60.0)
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=65.0, draft_idle_sec=60.0)
        self.assertNotIn("ctrl+e", [k for call in self.fake.keys for k in call])
        self.assertEqual(len(self.fake.prompts), 1)
        self.fake.agents[0].update(agent_status="working", state_change_seq=2)
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=66.0)[0])

        self.fake.agents[0]["agent_status"] = "idle"
        self.fake.keys.clear()
        restored, msg = mod.try_restore_stashed_draft(self.client, gate.input_guard)
        self.assertTrue(restored, msg)
        self.assertEqual(self.fake.sent_texts, [("w1:p1", "line one"), ("w1:p1", "line two")])
        self.assertEqual(self.fake.keys, [["w1:p1", "ctrl+j"]])

    def test_restore_failure_keeps_draft_file_and_logs(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=1)]
        draft_text = "do not lose this draft"
        self.fake.reads["manager"] = _copilot_screen(draft_text)
        self._install_copilot_clear_handler("manager")
        gate = mod.NotifyGate()
        pending = [self.done_event()]
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0, draft_idle_sec=30.0)
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=35.0, draft_idle_sec=30.0)
        draft_path = gate.input_guard.stashed_draft.path
        self.assertTrue(draft_path.is_file())

        self.fake.send_text_error = "pane_send_failed"
        restored, msg = mod.try_restore_stashed_draft(self.client, gate.input_guard)
        self.assertFalse(restored)
        self.assertIn("failed to restore", msg)
        self.assertIn(draft_path.as_posix(), msg)
        self.assertTrue(draft_path.is_file())
        self.assertEqual(draft_path.read_text(encoding="utf-8"), draft_text)

    def test_unreliable_or_unclearable_draft_falls_back_to_waiting_and_herdr_notification_once(self) -> None:
        # Case A: collapsed paste token -> cannot read full draft reliably -> no clear keys, raises Herdr notification once.
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle")]
        self.fake.reads["manager"] = _copilot_screen("[Pasted text #1 +15 lines] review this")
        gate = mod.NotifyGate()
        pending = [self.done_event()]
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0, draft_idle_sec=60.0)
        ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=65.0, draft_idle_sec=60.0)
        self.assertFalse(ok)
        self.assertIn("non-input alert", reason)
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(len(self.fake.notifications), 1)
        self.assertIn("1 pending orch event", " ".join(self.fake.notifications[0]))

        # Subsequent polls stay silent and do not spam notifications; once box is empty, wakeup delivers.
        self.assertEqual(
            mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=80.0, draft_idle_sec=60.0),
            (False, ""),
        )
        self.assertEqual(len(self.fake.notifications), 1)
        self.fake.reads["manager"] = _copilot_screen("")
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=95.0, quiet_sec=2.0, draft_idle_sec=60.0)
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=98.0, quiet_sec=2.0, draft_idle_sec=60.0)
        self.assertEqual(len(self.fake.prompts), 1)

        # Case B: clear keys fail to empty the box (e.g. Vim normal mode) -> draft saved once, alert once, no injection.
        self.fake = FakeHerdr()
        self.client = mod.HerdrClient(runner=self.fake.runner)
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle")]
        self.fake.reads["manager"] = _copilot_screen("stuck in vim mode")
        gate = mod.NotifyGate()
        pending = [self.done_event()]
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0, draft_idle_sec=60.0)
        ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=65.0, draft_idle_sec=60.0)
        self.assertFalse(ok)
        self.assertIn("non-input alert", reason)
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(len(self.fake.notifications), 1)
        saved_count = len(list((self.orch_dir / "drafts").glob("*.txt")))
        self.assertEqual(saved_count, 1)
        # Next poll must not duplicate draft files, keys, or notifications.
        self.assertEqual(
            mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=80.0, draft_idle_sec=60.0),
            (False, ""),
        )
        self.assertEqual(len(list((self.orch_dir / "drafts").glob("*.txt"))), saved_count)
        self.assertEqual(len(self.fake.notifications), 1)

    def test_clear_and_resume_paths_guarded_against_user_typing(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle")]
        req_path = self.orch_dir / mod.CLEAR_REQUEST
        req_path.write_text(
            json.dumps({"manager": "manager", "requested_at": time.time() - 10, "phase": "requested"}),
            encoding="utf-8",
        )
        guard = mod.InputGuardState()

        # 1. User typing before /clear -> deferred; /clear not sent.
        self.fake.reads["manager"] = _copilot_screen("wait before clearing")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None, input_guard=guard, now=0.0)
        self.assertEqual(state, "waiting")
        self.assertIn("deferred", msg)
        self.assertEqual(self.fake.prompts, [])

        # 2. User clears draft; after quiet period, /clear runs, THEN user starts typing during post-/clear wait -> resume deferred!
        self.fake.reads["manager"] = _copilot_screen("")
        mod.process_clear_request(self.client, self.orch_dir, lambda _s: None, input_guard=guard, now=2.0, quiet_sec=2.0)
        self.assertEqual(self.fake.prompts, [])  # still in quiet period

        self.fake.on_prompt = lambda _t, text: (
            self.fake.reads.__setitem__("manager", _copilot_screen("user typed after clear"))
            if text == "/clear" else None
        )
        state, msg = mod.process_clear_request(
            self.client, self.orch_dir, lambda _s: None, input_guard=guard, now=5.0, quiet_sec=2.0,
        )
        self.assertEqual(state, "waiting")
        self.assertIn("clear resume deferred", msg)
        self.assertEqual(self.fake.prompts, [("manager", "/clear")])
        self.assertEqual(json.loads(req_path.read_text(encoding="utf-8"))["phase"], "cleared")

        # 3. User finishes/clears input -> only resume prompt is sent (never clears twice).
        self.fake.on_prompt = None
        self.fake.reads["manager"] = _copilot_screen("")
        mod.process_clear_request(self.client, self.orch_dir, lambda _s: None, input_guard=guard, now=8.0, quiet_sec=2.0)
        state, msg = mod.process_clear_request(
            self.client, self.orch_dir, lambda _s: None, input_guard=guard, now=11.0, quiet_sec=2.0,
        )
        self.assertEqual(state, "done", msg)
        self.assertFalse(req_path.exists())
        self.assertEqual(len(self.fake.prompts), 2)
        self.assertIn("STATE.md", self.fake.prompts[1][1])

        # 4. Manual `resume` subcommand refuses to splice into non-empty composer unless --force.
        self.fake.reads["manager"] = _copilot_screen("partial manual prompt")
        args = mod.build_parser().parse_args(["resume", "manager", "--orch-dir", str(self.orch_dir)])
        with self.assertRaises(mod.HerdrError) as raised, contextlib.redirect_stderr(io.StringIO()):
            mod.cmd_resume(args, self.client)
        self.assertEqual(raised.exception.code, "target_composing")

    def test_watch_cli_parses_draft_idle_sec_flag(self) -> None:
        args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir), "--draft-idle-sec", "180"])
        self.assertEqual(args.draft_idle_sec, 180.0)
        default_args = mod.build_parser().parse_args(["watch", "--orch-dir", str(self.orch_dir)])
        self.assertEqual(default_args.draft_idle_sec, 300.0)

    def test_watch_loop_stashes_delivers_and_restores_abandoned_draft(self) -> None:
        draft_text = "follow up on metrics"
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=1)]
        self.fake.reads["manager"] = _copilot_screen(draft_text)
        self.fake.advance_on_prompt = True
        self._install_copilot_clear_handler("manager")
        event = self.done_event("T-29")
        fake_watcher = mock.Mock()
        polls = {"n": 0}
        def poll_once(*_a: Any, **_kw: Any) -> list[Any]:
            polls["n"] += 1
            if polls["n"] == 1:
                return [event]
            # After wakeup prompt moved manager to working, simulate manager finishing turn and returning to idle.
            if self.fake.prompts and self.fake.agents[0]["agent_status"] == "working":
                self.fake.agents[0]["agent_status"] = "idle"
            return []
        fake_watcher.poll_once.side_effect = poll_once
        args = mod.build_parser().parse_args([
            "watch", "--orch-dir", str(self.orch_dir), "--notify", "manager",
            "--draft-idle-sec", "0.25", "--interval", "0.2", "--timeout-sec", "2.0",
            "--no-log", "--quiet",
        ])
        with (mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher),
              mock.patch.object(mod, "DEFAULT_INPUT_RECHECK_SEC", 0.0),
              contextlib.redirect_stdout(io.StringIO())):
            rc = mod.cmd_watch(args, self.client)
        self.assertEqual(rc, 124)  # daemon runs until timeout after completing stash->deliver->restore
        self.assertNotIn("ctrl+e", [k for call in self.fake.keys for k in call])
        self.assertEqual(len(self.fake.prompts), 1)
        self.assertIn("drafts/", self.fake.prompts[0][1])
        self.assertEqual(self.fake.sent_texts, [("w1:p1", draft_text)])
        draft_files = list((self.orch_dir / "drafts").glob("*.txt"))
        self.assertEqual(len(draft_files), 1)
        self.assertEqual(draft_files[0].read_text(encoding="utf-8"), draft_text)

    def test_clear_keys_opening_modal_or_unrecognized_screen_aborts_without_stash_or_duplicate(self) -> None:
        # Subcase 1: clear keys open a modal (pane becomes blocked with modal footer).
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=1)]
        self.fake.reads["manager"] = _copilot_screen("hello world draft")
        def open_modal(_t: str, _keys: list[str]) -> None:
            self.fake.agents[0]["agent_status"] = "blocked"
            self.fake.reads["manager"] = COPILOT_ENV_MODAL
        self.fake.on_send_keys = open_modal
        gate = mod.NotifyGate()
        pending = [self.done_event()]
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0, draft_idle_sec=30.0)
        ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=35.0, draft_idle_sec=30.0)
        self.assertFalse(ok)
        self.assertIn("non-input alert", reason)
        # Must abort immediately after the first key sequence (no fallback keys sent into the modal!).
        self.assertEqual(len(self.fake.keys), 1)
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(len(pending), 1)
        self.assertEqual(gate.input_guard.stashed_drafts, [])
        self.assertEqual(len(self.fake.notifications), 1)

        # User presses esc, clears/sends their draft -> no duplicate is typed back, and queued wakeup delivers.
        self.fake.agents[0]["agent_status"] = "idle"
        self.fake.reads["manager"] = _copilot_screen("")
        self.assertEqual(mod.try_restore_stashed_draft(self.client, gate.input_guard), (False, ""))
        self.assertEqual(self.fake.sent_texts, [])
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=50.0, quiet_sec=2.0, draft_idle_sec=30.0)
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=53.0, quiet_sec=2.0, draft_idle_sec=30.0)
        self.assertEqual(len(self.fake.prompts), 1)

        # Subcase 2: screen becomes unrecognized (found=False) even while status stays idle -> must NOT count as empty!
        self.fake = FakeHerdr()
        self.client = mod.HerdrClient(runner=self.fake.runner)
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=1)]
        self.fake.reads["manager"] = _copilot_screen("hello world draft")
        self.fake.on_send_keys = lambda _t, _keys: self.fake.reads.__setitem__(
            "manager", "Some unexpected overlay screen\nwithout any composer box\n"
        )
        gate = mod.NotifyGate()
        pending = [self.done_event()]
        mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0, draft_idle_sec=30.0)
        ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=35.0, draft_idle_sec=30.0)
        self.assertFalse(ok)
        self.assertIn("non-input alert", reason)
        self.assertEqual(len(self.fake.keys), 1)  # aborted immediately, no second key sequence
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(gate.input_guard.stashed_drafts, [])
        self.assertEqual(len(self.fake.notifications), 1)

    def test_multiple_stashed_drafts_preserved_and_restored_in_order(self) -> None:
        self.fake.agents = [make_agent("w1:p1", name="manager", status="idle", state_change_seq=1)]
        self._install_copilot_clear_handler("manager")
        gate = mod.NotifyGate()

        # First abandoned draft stashed for T-01 wakeup.
        pending1 = [self.done_event("T-01")]
        self.fake.reads["manager"] = _copilot_screen("first draft")
        mod.try_notify_manager(self.client, "manager", pending1, self.state, gate, now=0.0, draft_idle_sec=30.0)
        mod.try_notify_manager(self.client, "manager", pending1, self.state, gate, now=35.0, draft_idle_sec=30.0)
        self.fake.agents[0].update(agent_status="working", state_change_seq=2)
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending1, self.state, gate, now=36.0)[0])

        # Before restore occurs, user types a second draft and walks away -> second stash must keep first draft too!
        self.fake.agents[0]["agent_status"] = "idle"
        self.fake.reads["manager"] = _copilot_screen("second draft")
        pending2 = [self.done_event("T-02")]
        mod.try_notify_manager(self.client, "manager", pending2, self.state, gate, now=50.0, draft_idle_sec=30.0)
        mod.try_notify_manager(self.client, "manager", pending2, self.state, gate, now=85.0, draft_idle_sec=30.0)
        self.assertEqual(len(gate.input_guard.stashed_drafts), 2)
        self.assertEqual([d.text for d in gate.input_guard.stashed_drafts], ["first draft", "second draft"])
        self.fake.agents[0].update(agent_status="working", state_change_seq=3)
        self.assertTrue(mod.try_notify_manager(self.client, "manager", pending2, self.state, gate, now=86.0)[0])

        # Manager returns to idle with empty box -> both drafts restored in chronological order via ctrl+j (no Enter).
        self.fake.agents[0]["agent_status"] = "idle"
        self.fake.keys.clear()
        restored, msg = mod.try_restore_stashed_draft(self.client, gate.input_guard)
        self.assertTrue(restored, msg)
        self.assertEqual(self.fake.sent_texts, [("w1:p1", "first draft"), ("w1:p1", "second draft")])
        self.assertEqual(self.fake.keys, [["w1:p1", "ctrl+j"]])
        self.assertEqual(gate.input_guard.stashed_drafts, [])

    def test_transcript_modal_hints_above_composer_do_not_hide_draft_across_clis(self) -> None:
        hints = [
            "Reply y and press enter to submit",
            "Use esc to cancel or ↑/↓ navigate · enter select [y/n]",
        ]
        draft = "my half typed draft"
        for hint in hints:
            layouts = [
                ("copilot", f" ● {hint}\n" + _copilot_screen(draft), f" ● {hint}\n" + _copilot_screen("")),
                ("claude", f" ● {hint}\n" + _claude_screen(draft), f" ● {hint}\n" + _claude_screen("")),
                ("claude", f" ● {hint}\n" + _claude_screen(draft, boxed=True), f" ● {hint}\n" + _claude_screen("", boxed=True)),
                ("codex", f"• {hint}\n" + _codex_screen(draft), f"• {hint}\n" + _codex_screen("Ask Codex to do anything")),
            ]
            for kind, draft_screen, empty_screen in layouts:
                with self.subTest(kind=kind, hint=hint[:24]):
                    cs_draft = mod.extract_composer_state(draft_screen, kind=kind)
                    self.assertTrue(cs_draft.found, msg=cs_draft)
                    self.assertTrue(cs_draft.has_text, msg=cs_draft)
                    self.assertEqual(cs_draft.composer_text, draft)

                    # Delivery must defer when a draft is present beneath a hint-like transcript line.
                    self.fake = FakeHerdr()
                    self.client = mod.HerdrClient(runner=self.fake.runner)
                    self.fake.agents = [make_agent("w1:p1", name="manager", kind=kind, status="idle")]
                    self.fake.reads["manager"] = draft_screen
                    pending = [self.done_event()]
                    gate = mod.NotifyGate()
                    ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0)
                    self.assertFalse(ok)
                    self.assertIn("deferred", reason)
                    self.assertEqual(self.fake.prompts, [])
                    self.assertEqual(len(pending), 1)

                    # When the composer beneath the same transcript hint is genuinely empty, it delivers immediately.
                    cs_empty = mod.extract_composer_state(empty_screen, kind=kind)
                    self.assertTrue(cs_empty.found, msg=cs_empty)
                    self.assertFalse(cs_empty.has_text, msg=cs_empty)
                    self.fake.reads["manager"] = empty_screen
                    gate2 = mod.NotifyGate()
                    mod.try_notify_manager(self.client, "manager", pending, self.state, gate2, now=0.0)
                    self.assertEqual(len(self.fake.prompts), 1)

    def test_real_modal_and_unrecognized_screen_never_treated_as_empty_for_delivery(self) -> None:
        ruled_modal = (
            "────────────────────────────────────────\n"
            "❯ This computer\n"
            "  GitHub Cloud\n"
            "────────────────────────────────────────\n"
            " ↑/↓ navigate · enter select · esc cancel\n"
        )
        boxed_headerless_modal = (
            "╭──────────────────────────────────────╮\n"
            "│ ❯ This computer                      │\n"
            "│   GitHub Cloud                       │\n"
            "│ ↑/↓ navigate · enter select · esc cancel │\n"
            "╰──────────────────────────────────────╯\n"
        )
        copilot_boxed_env_modal = (
            "╭─────────────────────────────────────────────────────╮\n"
            "│ Where should this session run?                      │\n"
            "│                                                     │\n"
            "│ ❯ This computer · /tmp/ws/esc to cancel             │\n"
            "│   New cloud sandbox                                 │\n"
            "│                                                     │\n"
            "│ ↑/↓ navigate · enter select · ctrl+o manage environments · esc cancel │\n"
            "╰─────────────────────────────────────────────────────╯\n"
        )
        claude_trust_dialog = (
            "────────────────────────────────────────\n"
            " Accessing workspace:\n"
            " /tmp/ws/esc to cancel\n"
            " ❯ No, exit\n"
            "   Yes, I trust this folder\n"
            " Enter to confirm · Esc to cancel\n"
        )
        codex_trust_dialog = (
            "  Folder access\n"
            "  /tmp/ws/esc to cancel\n"
            "› 1. Trust and continue\n"
            "  2. Back to Agent Command Center\n"
            "  enter continue · esc back\n"
        )
        codex_hooks_dialog = (
            "  Hooks need review\n"
            "  1 hook is new or changed.\n"
            "› 1. Review hooks\n"
            "  2. Trust all and continue\n"
            "  3. Continue without trusting (hooks won't run)\n"
            "  enter confirm · esc skip\n"
        )
        codex_hooks_table_dialog = (
            "  Hooks\n"
            "  Event                 Installed   Active      Review      Description\n"
            "› PreToolUse            1           0           1           Before a tool executes\n"
            "  PostToolUse           0           0           0           After a tool executes\n"
            "  t trust all · enter review · esc close\n"
        )
        codex_unnumbered_picker = (
            "› Local workspace · /tmp/a\n"
            "  Cloud sandbox · /tmp/b\n"
            "  ↑/↓ navigate · enter select · esc cancel\n"
        )
        modal_screens = [
            ("copilot", COPILOT_ENV_MODAL),
            ("copilot", copilot_boxed_env_modal),
            ("copilot", COPILOT_APPROVAL_DIALOG),
            ("copilot", ruled_modal),
            ("copilot", boxed_headerless_modal),
            ("claude", (FIXTURES / "claude-blocked.txt").read_text(encoding="utf-8")),
            ("claude", claude_trust_dialog),
            ("codex", codex_trust_dialog),
            ("codex", codex_hooks_dialog),
            ("codex", codex_hooks_table_dialog),
            ("codex", codex_unnumbered_picker),
            ("copilot", "Unrecognized screen\nwith arbitrary non-composer lines\n"),
        ]
        for kind, screen in modal_screens:
            with self.subTest(kind=kind, sample=screen[:40]):
                cs = mod.extract_composer_state(screen, kind=kind)
                self.assertFalse(cs.found, msg=cs)
                self.assertFalse(cs.has_text, msg=cs)

                # Even if Herdr reports idle while a modal/unrecognized screen is shown, delivery must defer (never empty!).
                self.fake = FakeHerdr()
                self.client = mod.HerdrClient(runner=self.fake.runner)
                self.fake.agents = [make_agent("w1:p1", name="manager", kind=kind, status="idle")]
                self.fake.reads["manager"] = screen
                pending = [self.done_event()]
                gate = mod.NotifyGate()
                ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0, draft_idle_sec=30.0)
                self.assertFalse(ok)
                self.assertIn("not recognized", reason)
                self.assertEqual(self.fake.prompts, [])
                self.assertEqual(len(pending), 1)

                # After draft_idle_sec unchanged, alerts once via Herdr notification without clearing or injecting.
                ok2, reason2 = mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=35.0, draft_idle_sec=30.0)
                self.assertFalse(ok2)
                self.assertIn("non-input alert", reason2)
                self.assertEqual(self.fake.keys, [])
                self.assertEqual(self.fake.prompts, [])
                self.assertEqual(len(self.fake.notifications), 1)

        # Manual `resume` without --force also refuses an unrecognized/modal screen.
        self.fake.reads["manager"] = COPILOT_ENV_MODAL
        args = mod.build_parser().parse_args(["resume", "manager", "--orch-dir", str(self.orch_dir)])
        with self.assertRaises(mod.HerdrError) as raised, contextlib.redirect_stderr(io.StringIO()):
            mod.cmd_resume(args, self.client)
        self.assertEqual(raised.exception.code, "target_not_ready")

    def test_codex_hint_like_thread_title_and_cwd_do_not_block_delivery(self) -> None:
        # D1-01 regression: Codex auto-generates thread titles in its model/cwd footer from user prompts;
        # hint-like thread titles/cwds (e.g. "Add Esc cancel shortcut") must never trigger modal detection.
        codex_footers = [
            "  GPT-5.3-Codex high · /tmp/t34ws · Add Esc cancel shortcut\n  ← for agents · ? for shortcuts\n",
            "  GPT-6-Sol high Fast · /tmp/esc to cancel · ↑/↓ navigate · enter select · esc cancel\n  ← for agents · ? for shortcuts\n",
            "  GPT-5.3-Codex high · /tmp/t34ws · esc to cancel\n",
            "  GPT-6.2-Sol high · /tmp/very-long-workspace-dir ·\n  esc to cancel\n  ← for agents · ? for shortcuts\n",
            "  gpt-5.4 · 95% left · /tmp/enter to submit ·\n  Add Esc cancel shortcut\n",
            "  GPT-6-Sol high · ~/code/skills · Fix [y/n] and enter to confirm\n  ← for agents · ? for shortcuts\n",
        ]
        for footer in codex_footers:
            empty_screen = "• Done.\n\n› Ask Codex to do anything\n" + footer
            draft_screen = "• Done.\n\n› my half typed draft\n" + footer
            with self.subTest(footer=footer.splitlines()[0][:55]):
                cs_empty = mod.extract_composer_state(empty_screen, kind="codex")
                self.assertTrue(cs_empty.found, msg=cs_empty)
                self.assertFalse(cs_empty.has_text, msg=cs_empty)
                self.assertEqual(cs_empty.fingerprint, "composer:empty")

                # Wakeup delivers immediately when empty.
                self.fake = FakeHerdr()
                self.client = mod.HerdrClient(runner=self.fake.runner)
                self.fake.agents = [make_agent("w1:p1", name="manager", kind="codex", status="done")]
                self.fake.reads["manager"] = empty_screen
                pending = [self.done_event()]
                gate = mod.NotifyGate()
                mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0)
                self.assertEqual(len(self.fake.prompts), 1)
                self.assertEqual(self.fake.notifications, [])

                # Manual `resume` without --force also succeeds.
                args = mod.build_parser().parse_args(["resume", "manager", "--orch-dir", str(self.orch_dir)])
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(mod.cmd_resume(args, self.client), 0)

                # Draft under the same hint-like footer still reads as has_text=True and defers delivery.
                cs_draft = mod.extract_composer_state(draft_screen, kind="codex")
                self.assertTrue(cs_draft.found, msg=cs_draft)
                self.assertTrue(cs_draft.has_text, msg=cs_draft)
                self.assertEqual(cs_draft.composer_text, "my half typed draft")
                self.fake.reads["manager"] = draft_screen
                self.fake.prompts.clear()
                gate_draft = mod.NotifyGate()
                ok, reason = mod.try_notify_manager(self.client, "manager", pending, self.state, gate_draft, now=0.0)
                self.assertFalse(ok)
                self.assertIn("typing", reason)
                self.assertEqual(self.fake.prompts, [])

    def test_copilot_and_claude_hint_like_footer_cwd_branch_title_do_not_block_delivery(self) -> None:
        empty_cases = [
            (
                "copilot",
                " ● Done.\n"
                " /tmp/esc to cancel [⎇ enter-to-select]  Session: Add Esc cancel shortcut\n"
                "────────────────────────────────────────\n"
                "❯ \n"
                "────────────────────────────────────────\n"
                " ~/code/skills [⎇ esc-to-cancel*%] · Add Esc cancel shortcut\n",
            ),
            (
                "copilot",
                "────────────────────────────────────────\n"
                "❯ \n"
                "────────────────────────────────────────\n"
                " ~/work/esc to cancel [⎇ enter to select*%]  Session: Fix [y/n] and enter to submit\n",
            ),
            (
                "copilot",
                "────────────────────────────────────────\n"
                "❯ \n"
                "────────────────────────────────────────\n"
                " ← open sidebar · Interactive · Allow All\n"
                " Add Esc cancel shortcut\n",
            ),
            (
                "copilot",
                "────────────────────────────────────────\n"
                "❯ \n"
                "────────────────────────────────────────\n"
                " ~/code/skills [⎇ main*%]\n"
                " esc to cancel\n",
            ),
            (
                "copilot",
                "❯ \n"
                " ← open sidebar · ~/code/skills [⎇ esc to cancel] · Interactive\n",
            ),
            (
                "claude",
                "────────────────────────────────────────\n"
                "❯ \n"
                "────────────────────────────────────────\n"
                "  ⏵⏵ bypass permissions on · ~/work/esc to cancel [⎇ enter to confirm] · Add Esc cancel shortcut\n",
            ),
            (
                "claude",
                "────────────────────────────────────────\n"
                "❯ \n"
                "────────────────────────────────────────\n"
                "  ~/code/skills (esc to cancel) · Fix [y/n] and enter to submit · Opus 4.5\n",
            ),
            (
                "claude",
                "╭──────────────────────────────────────╮\n"
                "│ >                                    │\n"
                "╰──────────────────────────────────────╯\n"
                "  ~/code/skills [⎇ esc to cancel] · Add Esc cancel shortcut · ? for shortcuts\n",
            ),
        ]
        for kind, screen in empty_cases:
            with self.subTest(kind=kind, tail=screen.splitlines()[-1][:55]):
                cs = mod.extract_composer_state(screen, kind=kind)
                self.assertTrue(cs.found, msg=cs)
                self.assertFalse(cs.has_text, msg=cs)
                self.assertEqual(cs.fingerprint, "composer:empty")

                self.fake = FakeHerdr()
                self.client = mod.HerdrClient(runner=self.fake.runner)
                self.fake.agents = [make_agent("w1:p1", name="manager", kind=kind, status="idle")]
                self.fake.reads["manager"] = screen
                pending = [self.done_event()]
                gate = mod.NotifyGate()
                mod.try_notify_manager(self.client, "manager", pending, self.state, gate, now=0.0)
                self.assertEqual(len(self.fake.prompts), 1)
                self.assertEqual(self.fake.notifications, [])

        # Multi-line boxed Claude draft containing hint-like prose must still read as a real draft.
        boxed_draft = (
            "╭──────────────────────────────────────╮\n"
            "│ > Please add                         │\n"
            "│   esc to cancel and enter to submit  │\n"
            "╰──────────────────────────────────────╯\n"
            "  ? for shortcuts\n"
        )
        cs_boxed = mod.extract_composer_state(boxed_draft, kind="claude")
        self.assertTrue(cs_boxed.found, msg=cs_boxed)
        self.assertTrue(cs_boxed.has_text, msg=cs_boxed)
        self.assertEqual(cs_boxed.composer_text, "Please add\nesc to cancel and enter to submit")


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

    def _write_state_md(self, pane_id: str, spec_cell: str) -> None:
        (self.orch_dir / "STATE.md").write_text(
            "## Panes\n"
            "| Name | Pane ID | Role | Kind / Model / Effort / Context | Status |\n"
            "| --- | --- | --- | --- | --- |\n"
            f"| manager | {pane_id} | orchestrator | {spec_cell} | active |\n",
            encoding="utf-8",
        )

    def test_clear_confirms_copilot_cancel_schedules_dialog_and_tells_manager(self) -> None:
        self.fake.agents[0]["agent_status"] = "blocked"
        self.fake.reads["manager"] = COPILOT_CANCEL_SCHEDULES_DIALOG
        path = self.write_request(phase="cleared", cleared_at=time.time())
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "waiting", msg)
        self.assertEqual(self.fake.keys, [["manager", "enter"]])
        self.assertEqual(len(self.fake.notifications), 1)
        self.assertEqual(json.loads(path.read_text())["dialogs_answered"], 1)

        self.fake.reads["manager"] = _copilot_screen("")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertEqual(len(self.fake.prompts), 1)
        self.assertIn("cancelled active schedules (2)", self.fake.prompts[0][1])
        self.assertFalse(path.exists())

    def test_unknown_post_clear_dialog_alerts_once_without_pressing_keys(self) -> None:
        self.fake.agents[0]["agent_status"] = "blocked"
        self.fake.reads["manager"] = COPILOT_APPROVAL_DIALOG
        path = self.write_request(phase="cleared", cleared_at=time.time() - mod.CLEAR_MODAL_ALERT_SEC - 1)
        for _ in range(2):
            state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
            self.assertEqual(state, "waiting")
            self.assertIn("user notified", msg)
            self.assertIn("hello.txt", msg)
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(len(self.fake.notifications), 1)
        self.assertEqual(self.fake.prompts, [])
        self.assertTrue(json.loads(path.read_text())["modal_alerted"])

    def test_request_clear_pins_live_model_when_state_md_has_none(self) -> None:
        self._write_state_md("w1:p1", "copilot / - / - / -")
        self.fake.panes["w1:p1"] = {"workspace_id": "w1", "procs": [{
            "pid": 4242, "argv": ["copilot", "--model", "gemini-4-hydrogen", "--allow-all"], "cwd": "/"}]}
        self.fake.panes["w1:p9"] = {"workspace_id": "w1", "procs": [{
            "argv": ["herdr-orch-watch", "watch", "--orch-dir", str(self.orch_dir), "--notify", "manager"], "cwd": "/"}]}
        (self.orch_dir / "watcher.json").write_text(json.dumps({"pane_id": "w1:p9"}), encoding="utf-8")
        args = mod.build_parser().parse_args(["request-clear", "--orch-dir", str(self.orch_dir), "--manager", "manager"])
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(mod.cmd_request_clear(args, self.client), 0)
        self.assertEqual(json.loads((self.orch_dir / mod.CLEAR_REQUEST).read_text())["model"], "gemini-4-hydrogen")
        self.assertIn("pins no model", err.getvalue())

    def test_manager_model_drift_reports_live_copilot_session_model(self) -> None:
        self._write_state_md("w1:p1", "copilot / gemini-4-hydrogen / high / long")
        home = self.tmp / "copilot-home"
        sdir = home / "session-state" / "sid-live"
        sdir.mkdir(parents=True)
        (sdir / "inuse.4242.lock").write_text("4242", encoding="utf-8")
        (sdir / "events.jsonl").write_text(
            json.dumps({"type": "session.start", "data": {"selectedModel": "gemini-4-hydrogen"}}) + "\n"
            + json.dumps({"type": "session.model_change", "data": {"newModel": "claude-opus-5.5"}}) + "\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"COPILOT_HOME": str(home)}):
            self.assertEqual(mod.copilot_live_session(4242), ("sid-live", "claude-opus-5.5"))
        self.fake.panes["w1:p1"] = {"workspace_id": "w1", "procs": [{
            "pid": 4242, "argv": ["copilot", "--model", "claude-opus-5.5", "--resume=sid-live"], "cwd": "/"}]}
        drift = mod.manager_model_drift(self.client, self.orch_dir, self.client.get_agent("manager"))
        self.assertIn("runs model claude-opus-5.5 but STATE.md/workers.json pin gemini-4-hydrogen", drift)
        self.assertIn("--relaunch-only", drift)

    def test_unknown_launch_model_uses_slash_model_without_relaunch(self) -> None:
        for kind, model in (("copilot", "claude-haiku-4.5"), ("claude", "claude-opus-5.5")):
            with self.subTest(kind=kind):
                self.fake = FakeHerdr()
                self.client = mod.HerdrClient(runner=self.fake.runner)
                self._write_state_md("wD:p2", f"{kind} / {model} / - / default")
                self.fake.agents = [make_agent("wD:p2", name="manager", kind=kind, status="idle", workspace_id="wD")]
                self.fake.panes["wD:p2"] = {
                    "workspace_id": "wD",
                    "procs": [{"pid": 1234, "argv": [kind, "--allow-all"], "cwd": "/"}],
                }
                path = self.write_request(manager="wD:p2")
                state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
                self.assertEqual(state, "done", msg)
                self.assertFalse(path.exists())
                self.assertEqual(self.fake.started, [])
                self.assertEqual([t for _, t in self.fake.prompts[:2]], ["/clear", f"/model {model}"])
                self.assertIn("STATE.md", self.fake.prompts[2][1])

    def test_known_matching_launch_model_skips_relaunch_and_slash_model(self) -> None:
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-hydrogen", "--allow-all"], "cwd": "/"}],
        }
        path = self.write_request(manager="wD:p2")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertFalse(path.exists())
        self.assertEqual(self.fake.started, [])
        self.assertEqual(len(self.fake.prompts), 2)
        self.assertEqual(self.fake.prompts[0][1], "/clear")
        self.assertIn("STATE.md", self.fake.prompts[1][1])

    def test_unknown_launch_model_with_context_mismatch_still_relaunches(self) -> None:
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / high / long")
        self.fake.strict_names = True
        self.fake.agents = [make_agent("wD:p2", name=None, status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--allow-all"], "cwd": "/"}],
        }
        path = self.write_request(manager="wD:p2")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertFalse(path.exists())
        self.assertEqual(self.fake.prompts[0], ("wD:p2", "/exit"))
        self.assertEqual(len(self.fake.started), 1)
        extra = self.fake.started[0][self.fake.started[0].index("--") + 1:]
        self.assertEqual(
            extra,
            ["--model", "gemini-4-hydrogen", "--context", "long_context", "--reasoning-effort", "high", "--allow-all"],
        )

    def test_codex_unknown_launch_model_and_explicit_model_switch(self) -> None:
        self._write_state_md("wD:p2", "codex / gpt-6.2-sol / high / -")
        self.fake.strict_names = True
        self.fake.agents = [make_agent("wD:p2", name="manager", kind="codex", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["codex", "--dangerously-bypass-approvals-and-sandbox"], "cwd": "/"}],
        }
        # Plain request-clear with unknown codex launch_model must not exit/kill or send unsupported /model.
        self.write_request(manager="wD:p2")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertIn("unverified", msg)
        self.assertEqual(self.fake.started, [])
        self.assertEqual([t for _, t in self.fake.prompts[:1]], ["/clear"])
        self.assertEqual(len(self.fake.prompts), 2)

        # Explicit --model on request-clear for codex (no /model <id>) still relaunches to switch model.
        self.fake.prompts.clear()
        self.write_request(manager="wD:p2", model="gpt-6.2-sol")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertEqual(self.fake.prompts[0], ("wD:p2", "/exit"))
        self.assertEqual(len(self.fake.started), 1)
        extra = self.fake.started[0][self.fake.started[0].index("--") + 1:]
        self.assertIn("-m", extra)
        self.assertEqual(extra[extra.index("-m") + 1], "gpt-6.2-sol")

        # Known codex -c model= mismatch relaunches and strips the old -c model= flag.
        self.fake.prompts.clear()
        self.fake.started.clear()
        self.fake.panes["wD:p2"]["procs"] = [{"pid": 1235, "argv": ["codex", "-c", "model=gpt-5.3", "--yolo"], "cwd": "/"}]
        self.write_request(manager="wD:p2")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        extra = self.fake.started[0][self.fake.started[0].index("--") + 1:]
        self.assertEqual(extra, ["-m", "gpt-6.2-sol", "-c", "model_reasoning_effort=high", "--yolo"])

    def test_choose_relaunch_agent_name_valid_lowercase_length_and_uniqueness(self) -> None:
        cand = mod.choose_relaunch_agent_name(None, "wD:p2", {"manager"})
        self.assertEqual(cand, "manager-wd-p2")
        self.assertRegex(cand, mod.AGENT_NAME_RE)

        long_a = mod.choose_relaunch_agent_name(None, "wWorkspaceVeryLongIdentifierAlpha:p1001", {"manager"})
        long_b = mod.choose_relaunch_agent_name(None, "wWorkspaceVeryLongIdentifierAlpha:p1002", {"manager"})
        for name in (long_a, long_b):
            self.assertRegex(name, mod.AGENT_NAME_RE)
            self.assertLessEqual(len(name), 32)
        self.assertNotEqual(long_a, long_b)

        max_pref = "a" * 32
        alt = mod.choose_relaunch_agent_name(max_pref, "wD:p2", {max_pref})
        self.assertRegex(alt, mod.AGENT_NAME_RE)
        self.assertLessEqual(len(alt), 32)
        self.assertNotEqual(alt, max_pref)

        for raw in ("Manager-UPPER", "99-bad", "wD:p2", "___"):
            sanitized = mod.choose_relaunch_agent_name(raw, "wD:p2", {"manager"})
            self.assertRegex(sanitized, mod.AGENT_NAME_RE)
            self.assertNotEqual(sanitized, "manager")

        # Repeated relaunches do not chain -2-2-2.
        nxt = mod.choose_relaunch_agent_name("manager-wd-p2-2", "wD:p2", {"manager-wd-p2", "manager-wd-p2-2"})
        self.assertEqual(nxt, "manager-wd-p2-3")

    def test_relaunch_avoids_lingering_idle_name_on_same_pane_and_active_idle_globally(self) -> None:
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")
        self.fake.strict_names = True
        self.fake.keep_idle_on_exit = True
        self.fake.agents = [
            make_agent("wD:p2", name="manager", status="idle", workspace_id="wD"),
            make_agent("w1:p1", name="manager-wd-p2", status="idle", workspace_id="w1"),
            make_agent("w2:p1", name="manager-wd-p2-2", status="working", workspace_id="w2"),
        ]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon", "--allow-all"], "cwd": "/"}],
        }
        path = self.write_request(manager="wD:p2")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertFalse(path.exists())
        self.assertEqual(len(self.fake.started), 1)
        chosen = self.fake.started[0][2]
        self.assertEqual(chosen, "manager-wd-p2-3")
        self.assertRegex(chosen, mod.AGENT_NAME_RE)

    def test_relaunch_retries_bounded_on_start_agent_name_conflict(self) -> None:
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")
        self.fake.strict_names = True
        self.fake.agents = [make_agent("wD:p2", name=None, status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}],
        }
        self.fake.start_errors = ["agent_name_taken", "agent_name_taken"]
        self.write_request(manager="wD:p2")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        attempted = [call[2] for call in self.fake.started]
        self.assertEqual(len(attempted), 3)
        self.assertEqual(len(set(attempted)), 3)
        for name in attempted:
            self.assertRegex(name, mod.AGENT_NAME_RE)

        # Exhausting all bounded retries marks request failed and stops at MAX_RELAUNCH_NAME_ATTEMPTS.
        self.fake.started.clear()
        self.fake.prompts.clear()
        self.fake.agents = [make_agent("wD:p2", name=None, status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"]["procs"] = [{"pid": 1235, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}]
        self.fake.start_error = "agent_name_taken"
        path = self.write_request(manager="wD:p2")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "error")
        self.assertIn("name conflict", msg)
        self.assertEqual(len(self.fake.started), mod.MAX_RELAUNCH_NAME_ATTEMPTS)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["phase"], "failed")

    def test_failed_relaunch_marks_failed_and_never_kills_manually_restarted_session(self) -> None:
        for mode in ("clear", "relaunch"):
            with self.subTest(mode=mode):
                self.fake = FakeHerdr()
                self.client = mod.HerdrClient(runner=self.fake.runner)
                self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")
                self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
                self.fake.panes["wD:p2"] = {
                    "workspace_id": "wD",
                    "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}],
                }
                self.fake.start_error = "agent_kind_unavailable"
                path = self.write_request(manager="wD:p2", mode=mode)
                state, _ = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
                self.assertEqual(state, "error")
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(saved["phase"], "failed")
                self.assertIn("start_agent failed", saved.get("error", ""))

                # User manually restarts a fresh session in wD:p2 within 10 minutes.
                self.fake.start_error = ""
                self.fake.prompts.clear()
                self.fake.started.clear()
                self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
                self.fake.panes["wD:p2"]["procs"] = [{"pid": 9999, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}]

                for _ in range(3):
                    self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None), ("none", ""))
                self.assertEqual(self.fake.prompts, [])
                self.assertEqual(self.fake.started, [])

                # Once past TTL, the failed record is cleaned up silently without killing the session.
                saved["failed_at"] = time.time() - mod.CLEAR_REQUEST_TTL - 5
                path.write_text(json.dumps(saved), encoding="utf-8")
                self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None), ("none", ""))
                self.assertFalse(path.exists())
                self.assertEqual(self.fake.prompts, [])

    def test_interrupted_relaunching_phase_does_not_rekill_restarted_session(self) -> None:
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        path = self.write_request(
            manager="wD:p2",
            phase="relaunching",
            pane_id="wD:p2",
            relaunch_pid=99999999,
            relaunch_started_at=time.time() - 5,
        )
        with mock.patch.object(mod, "_pid_alive", return_value=False):
            state, _ = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "error")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["phase"], "failed")
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None), ("none", ""))
        self.assertEqual(self.fake.prompts, [])

        # A live foreign watcher PID within lease is treated as in-progress without clobbering.
        path = self.write_request(
            manager="wD:p2",
            phase="relaunching",
            pane_id="wD:p2",
            relaunch_pid=os.getpid() + 1,
            relaunch_started_at=time.time() - 5,
        )
        with mock.patch.object(mod, "_pid_alive", return_value=True):
            state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "waiting")
        self.assertIn("in progress", msg)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["phase"], "relaunching")
        self.assertEqual(self.fake.prompts, [])

    def test_relaunch_pre_send_exit_error_reverts_to_requested(self) -> None:
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")
        self.fake.strict_names = True
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}],
        }
        self.fake.prompt_error = {"code": "agent_blocked", "message": "blocked"}
        path = self.write_request(manager="wD:p2", phase="requested")
        state, _ = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "error")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["phase"], "requested")

        # Once the transient pre-send block clears, the request can still complete.
        self.fake.prompt_error = None
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertFalse(path.exists())

    def test_failed_relaunch_after_start_not_ready_or_stuck_exit_never_rekills(self) -> None:
        # Case 1: start_agent launches a new agent that blocks on an unknown startup dialog.
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")
        self.fake.strict_names = True
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}],
        }
        self.fake.start_status = "blocked"
        self.fake.reads["wD:p2"] = _copilot_screen("")
        self.fake.on_start_agent = lambda _args: self.fake.reads.__setitem__(
            "wD:p2", "│ Allow unknown MCP tool? │\n│ ❯ 1. Yes │"
        )
        path = self.write_request(manager="wD:p2", phase="requested")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "error")
        self.assertIn("not ready", msg)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["phase"], "failed")

        # User resolves the dialog manually -> new agent becomes idle -> watcher must NOT kill it.
        self.fake.agents[0]["agent_status"] = "idle"
        self.fake.prompts.clear()
        self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None), ("none", ""))
        self.assertEqual(self.fake.prompts, [])

        # Case 2: /exit is sent, pane does not return to idle shell in time -> marked failed, never re-kills.
        self.fake = FakeHerdr()
        self.client = mod.HerdrClient(runner=self.fake.runner)
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}],
        }
        # Keep procs non-empty even after /exit to simulate a slow-exiting CLI.
        orig_runner = self.fake.runner
        def slow_exit_runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
            res = orig_runner(cmd, timeout)
            if "/exit" in cmd:
                self.fake.panes["wD:p2"]["procs"] = [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}]
            return res
        self.client = mod.HerdrClient(runner=slow_exit_runner)
        path = self.write_request(manager="wD:p2", phase="requested")
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "error")
        self.assertIn("idle shell", msg)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["phase"], "failed")

        # User restarts a new session -> next poll must be a no-op.
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.prompts.clear()
        self.assertEqual(mod.process_clear_request(self.client, self.orch_dir, lambda _s: None), ("none", ""))
        self.assertEqual(self.fake.prompts, [])

    def test_concurrent_request_before_pre_exit_cas_aborts_without_sending_exit(self) -> None:
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}],
        }
        path = self.write_request(request_id="req-old", manager="wD:p2", phase="requested")
        orig_pinfo = self.client.pane_process_info
        def race_pinfo(pane_id: str) -> dict[str, Any]:
            info = orig_pinfo(pane_id)
            mod._write_clear_request(self.orch_dir, {
                "request_id": "req-new",
                "manager": "wD:p2",
                "requested_at": time.time(),
                "phase": "requested",
                "mode": "clear",
            })
            return info
        with mock.patch.object(self.client, "pane_process_info", side_effect=race_pinfo):
            state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "waiting")
        self.assertIn("superseded", msg)
        self.assertEqual(self.fake.prompts, [])
        disk = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((disk["request_id"], disk["phase"]), ("req-new", "requested"))

    def test_watch_resumes_wakeups_after_failed_relaunch(self) -> None:
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD", state_change_seq=1)]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}],
        }
        self.fake.start_error = "agent_kind_unavailable"
        self.fake.advance_on_prompt = True
        self.write_request(manager="wD:p2", phase="requested")
        event = mod.WatchEvent("", "completed", "worker", "wD:p3", "working", "done")
        fake_watcher = mock.Mock()
        fake_watcher.poll_once.side_effect = [[event]]
        # After start_agent fails, simulate the user manually restarting the manager before the next poll.
        self.fake.on_start_agent = lambda _args: self.fake.agents.append(
            make_agent("wD:p2", name="manager", status="idle", workspace_id="wD", state_change_seq=2)
        )
        args = mod.build_parser().parse_args([
            "watch", "--orch-dir", str(self.orch_dir), "--once", "--notify", "wD:p2",
            "--interval", "0.05", "--timeout-sec", "3", "--quiet", "--no-log",
        ])
        with mock.patch.object(mod, "OrchWatcher", return_value=fake_watcher), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.cmd_watch(args, self.client), 0)
        # Exactly one /exit (from the failed relaunch), then the wakeup digest delivered to the restarted session.
        self.assertEqual([t for _, t in self.fake.prompts if t == "/exit"], ["/exit"])
        self.assertTrue(any("COMPLETED worker" in t for _, t in self.fake.prompts))

    def test_concurrent_new_request_not_overwritten_or_deleted_on_failure_or_success(self) -> None:
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")

        def write_new_req(req_id: str) -> dict[str, Any]:
            payload = {
                "request_id": req_id,
                "manager": "wD:p2",
                "requested_at": time.time(),
                "reason": "concurrent-new",
                "phase": "requested",
                "mode": "clear",
            }
            mod._write_clear_request(self.orch_dir, payload)
            return payload

        # 1. Relaunch failure must not overwrite concurrent Request B with phase="failed".
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}],
        }
        self.fake.start_error = "agent_kind_unavailable"
        self.fake.on_start_agent = lambda _args: write_new_req("req-B-fail")
        path = self.write_request(request_id="req-A-fail", manager="wD:p2", mode="clear")
        state, _ = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "error")
        disk = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((disk["request_id"], disk["phase"]), ("req-B-fail", "requested"))

        # 2. Relaunch-only success must not delete concurrent Request B.
        self.fake.start_error = ""
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"]["procs"] = [{"pid": 1235, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}]
        self.fake.on_start_agent = lambda _args: write_new_req("req-B-relaunch-ok")
        path = self.write_request(request_id="req-A-relaunch-ok", manager="wD:p2", mode="relaunch")
        state, _ = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done")
        disk = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((disk["request_id"], disk["phase"]), ("req-B-relaunch-ok", "requested"))

        # 3. Clear resume completion must not delete concurrent Request B.
        self.fake.on_start_agent = None
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"]["procs"] = [{"pid": 1236, "argv": ["copilot", "--model", "gemini-4-hydrogen"], "cwd": "/"}]
        self.fake.on_prompt = lambda _target, text: write_new_req("req-B-clear-ok") if "STATE.md" in text else None
        path = self.write_request(request_id="req-A-clear-ok", manager="wD:p2", mode="clear")
        state, _ = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done")
        disk = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((disk["request_id"], disk["phase"]), ("req-B-clear-ok", "requested"))

    def test_relaunched_resume_retry_uses_recorded_pane_id_after_name_change(self) -> None:
        self._write_state_md("wD:p2", "copilot / gemini-4-hydrogen / - / default")
        self.fake.strict_names = True
        self.fake.keep_idle_on_exit = True
        self.fake.agents = [make_agent("wD:p2", name="manager", status="idle", workspace_id="wD")]
        self.fake.panes["wD:p2"] = {
            "workspace_id": "wD",
            "procs": [{"pid": 1234, "argv": ["copilot", "--model", "gemini-4-carbon"], "cwd": "/"}],
        }
        # Fail only the resume prompt (allow /exit), so phase="relaunched" is persisted.
        def fail_resume(_target: str, text: str) -> None:
            self.fake.prompt_error = {"code": "timeout", "message": "resume timed out"} if "STATE.md" in text else None
        self.fake.on_prompt = fail_resume
        path = self.write_request(manager="manager")
        state, _ = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "error")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((saved["phase"], saved["pane_id"], saved["agent_name"]), ("relaunched", "wD:p2", "manager-wd-p2"))

        # Even if another pane later claims the old "manager" name, retry targets wD:p2 without relaunching again.
        self.fake.on_prompt = None
        self.fake.prompt_error = None
        self.fake.agents.append(make_agent("w9:p9", name="manager", status="idle", workspace_id="w9"))
        self.fake.started.clear()
        self.fake.prompts.clear()
        state, msg = mod.process_clear_request(self.client, self.orch_dir, lambda _s: None)
        self.assertEqual(state, "done", msg)
        self.assertFalse(path.exists())
        self.assertEqual(self.fake.started, [])
        self.assertEqual(len(self.fake.prompts), 1)
        self.assertEqual(self.fake.prompts[0][0], "wD:p2")
        self.assertIn("STATE.md", self.fake.prompts[0][1])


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
        # Both the reference file and inline fallback must match and never self-trigger marker detection.
        ref_suffix = (SCRIPT_PATH.parent.parent / "references/worker-prompt-suffix.md").read_text(encoding="utf-8").strip()
        self.assertEqual(mod.WORKER_HANDOFF_SUFFIX.strip(), ref_suffix)
        fallback_echo = mod.WORKER_HANDOFF_SUFFIX.replace("<TASK_ID>", "T-04").replace(
            "<REPORT_PATH>", (self.orch_dir / "reports/T-04.md").as_posix()
        )
        self.assertIsNone(mod.parse_terminal_marker(f"Do X\n\n{fallback_echo}\n"))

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
        # Self-contained: a Manager cleared with /clear can resume from the wakeup alone,
        # while keeping state_path once in the header to save tokens.
        state_posix = (self.orch_dir / "STATE.md").as_posix()
        self.assertEqual(digest.count(state_posix), 1)
        self.assertIn("if cleared, read STATE.md first", digest)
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
        resume_out = out.getvalue()
        self.assertIn("Reload `orch-manager` skill", resume_out)
        self.assertIn(f"read `{(self.orch_dir / 'STATE.md').as_posix()}` first", resume_out)
        self.assertIn(f"ensure-watcher --orch-dir {self.orch_dir}", resume_out)
        self.assertIn(f"status --orch-dir {self.orch_dir}", resume_out)
        self.assertIn(f"review list --orch-dir {self.orch_dir}", resume_out)
        self.assertNotIn("--session", resume_out)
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


class ReviewGateTests(unittest.TestCase):
    gate = "task.T-01"
    initial = "a" * 40
    fixed = "b" * 40

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.orch = Path(directory.name) / ".orch"
        self.registry = self.orch / "review_gates.json"
        self.fake = FakeHerdr()
        self.fake.agents = [make_agent(f"w1:p{index}", name=name) for index, name in
                            enumerate(("reviewer", "advisor", "coder"), 1)]
        self.client = mod.HerdrClient(runner=self.fake.runner)
        self.parser = mod.build_parser()
        self.cli("init")

    def cli(self, *words: str, machine: str = "", orch: Path | None = None) -> tuple[int, str]:
        prefix = ["--machine", machine] if machine else []
        output = io.StringIO()
        with mock.patch.object(mod, "HerdrClient", return_value=self.client), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = mod.main([*prefix, *words, "--orch-dir", str(orch or self.orch)])
        return status, output.getvalue()

    def open(self, *extra: str, reviewer: str = "reviewer") -> tuple[int, str]:
        return self.cli("review", "open", self.gate, "--reviewer", reviewer, "--members", "T-01",
                        "--sha", self.initial, *extra)

    def dispatch_args(self, role: str, task: str, *extra: str, pane: str = "") -> list[str]:
        targets = {"blocking": "reviewer", "advisory": "advisor", "fix": "coder"}
        return ["dispatch", pane or targets[role], "--task", task, "--review-gate", self.gate,
                "--review-role", role, "--prompt", "Frozen scope", *extra]

    def assign(self, role: str, task: str, *extra: str, pane: str = "") -> tuple[int, str]:
        return self.cli(*self.dispatch_args(role, task, *extra, pane=pane))

    def report(self, task: str) -> Path:
        path = self.orch / "reports" / f"{task}.md"
        path.write_text("# Review result\n- Status: DONE\n- Evidence: probe output\n", encoding="utf-8")
        return path

    def record(self, task: str, result: str, *extra: str) -> tuple[int, str]:
        return self.cli("review", "record", self.gate, "--task", task, "--result", result, *extra)

    def verdict(self, task: str, result: str, *extra: str) -> None:
        self.report(task)
        status, output = self.record(task, result, *extra)
        self.assertEqual(status, 0, output)

    def row(self) -> dict[str, Any]:
        return json.loads(self.registry.read_text(encoding="utf-8"))["gates"][self.gate]

    def fix_after_failure(self, task: str = "fix-1", sha: str = "b" * 40) -> None:
        self.assertEqual(self.assign("fix", task)[0], 0)
        self.verdict(task, "verified", "--sha", sha)

    def test_cap_two_terminal_and_no_reopen_or_overlapping_units(self) -> None:
        self.assertEqual(self.open("--cap", "2")[0], 0)
        self.assertEqual(self.assign("fix", "early-fix")[0], 2)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "fail", "--open-ids", "H1,H2")
        self.fix_after_failure()
        self.assertEqual(self.assign("fix", "extra-fix")[0], 2)
        self.assertEqual(self.assign("blocking", "review-2")[0], 0)
        self.assertEqual(self.row()["phase"], "REVIEWING")
        self.verdict("review-2", "fail", "--fixed-ids", "H1,H2", "--open-ids", "D2-regression")
        row = self.row()
        self.assertEqual((row["round"], row["phase"], row["selected"]), (2, "ACCEPTED_WITH_RISKS", self.fixed))
        self.assertEqual(self.assign("blocking", "review-3", "--dry-run", "--force")[0], 2)
        self.assertEqual(self.assign("fix", "cap-fix")[0], 2)
        self.assertEqual(self.open()[0], 2)
        self.assertEqual(self.cli("review", "open", "batch.B", "--reviewer", "reviewer", "--members", "T-01,T-02",
                                  "--sha", self.initial)[0], 2)
        self.assertNotIn(self.gate, self.cli("review", "list")[1])
        self.assertIn("2/2 ACCEPTED_WITH_RISKS", self.cli("review", "list", "--gate", self.gate)[1])

    def test_default_cap_three_refuses_fourth_round(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.row()["cap"], 3)
        prior_ids = ""
        for round_no, open_ids in enumerate(("H1,H2,H3", "D2-H1,D2-H2", "D3-H1"), 1):
            task = f"review-{round_no}"
            self.assertEqual(self.assign("blocking", task)[0], 0)
            self.verdict(task, "fail", "--open-ids", open_ids, "--fixed-ids", prior_ids)
            prior_ids = open_ids
            if round_no < 3:
                self.fix_after_failure(f"fix-{round_no}", str(round_no) * 40)
        self.assertEqual(self.row()["round"], 3)
        self.assertEqual(self.row()["phase"], "ACCEPTED_WITH_RISKS")
        self.assertNotIn("NON_CONVERGED", self.row().get("flags", []))
        self.assertEqual(self.assign("blocking", "review-4")[0], 2)

    def test_non_converged_delta_escalates_still_open_critical(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "fail", "--critical-ids", "C1", "--open-ids", "H1")
        self.fix_after_failure()
        self.assertEqual(self.assign("blocking", "review-2")[0], 0)
        self.verdict("review-2", "fail", "--critical-ids", "C1", "--fixed-ids", "H1")
        row = self.row()
        self.assertEqual((row["phase"], row["selected"], row["open_ids"]), ("ESCALATED", "", ["C1"]))
        self.assertIn("NON_CONVERGED", row["flags"])
        self.assertEqual(self.assign("fix", "fix-2")[0], 2)
        self.assertEqual(self.assign("blocking", "review-3")[0], 2)

    def test_non_converged_delta_accepts_risks_when_blocker_count_does_not_fall(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "fail", "--open-ids", "H1")
        self.fix_after_failure()
        self.assertEqual(self.assign("blocking", "review-2")[0], 0)
        self.verdict("review-2", "fail", "--fixed-ids", "H1", "--open-ids", "D2-H2")
        row = self.row()
        self.assertEqual((row["phase"], row["selected"], row["open_ids"]), ("ACCEPTED_WITH_RISKS", self.fixed, ["D2-H2"]))
        self.assertIn("NON_CONVERGED", row["flags"])
        self.assertEqual(self.assign("fix", "fix-2")[0], 2)
        self.assertEqual(self.assign("blocking", "review-3")[0], 2)

    def test_converging_delta_below_cap_remains_fix_ready(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "fail", "--open-ids", "H1,H2")
        self.fix_after_failure()
        self.assertEqual(self.assign("blocking", "review-2")[0], 0)
        self.verdict("review-2", "fail", "--fixed-ids", "H1,H2", "--open-ids", "D2-H3")
        row = self.row()
        self.assertEqual((row["round"], row["cap"], row["phase"], row["selected"]), (2, 3, "FIX_READY", ""))
        self.assertEqual(self.assign("fix", "fix-2")[0], 0)

    def test_caps_four_and_five_open_without_approval(self) -> None:
        for cap in (4, 5):
            with self.subTest(cap=cap):
                unit = f"T-0{cap}"
                gate = f"task.{unit}"
                self.assertEqual(self.cli("review", "open", gate, "--reviewer", "reviewer", "--members", unit,
                                          "--sha", self.initial, "--cap", str(cap))[0], 0)
                result, listing = self.cli("review", "list", "--gate", gate)
                self.assertEqual(result, 0, listing)
                self.assertIn(f"{gate} 0/{cap} READY", listing)

    def test_caps_one_and_six_are_rejected(self) -> None:
        for cap in (1, 6):
            with self.subTest(cap=cap), self.assertRaises(SystemExit) as raised:
                self.open("--cap", str(cap))
            self.assertEqual(raised.exception.code, 2)
        self.assertFalse(self.registry.exists())

    def test_concurrent_reservation_and_resume_keep_round_count(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.cli("review", "open", "task.T-02", "--reviewer", "reviewer", "--members", "T-02",
                                  "--sha", self.initial)[0], 0)
        entered, release = threading.Event(), threading.Event()
        args = self.parser.parse_args([*self.dispatch_args("blocking", "review-1"), "--orch-dir", str(self.orch)])

        def prompt(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            entered.set()
            self.assertTrue(release.wait(5))
            return {}

        with mock.patch.object(self.client, "prompt_agent", side_effect=prompt), concurrent.futures.ThreadPoolExecutor() as pool:
            first = pool.submit(mod.cmd_dispatch, args, self.client)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.assign("blocking", "competing", "--force")[0], 2)
                self.assertEqual(self.cli("dispatch", "reviewer", "--task", "parallel-gate", "--prompt", "x", "--review-gate",
                                          "task.T-02", "--review-role", "blocking")[0], 2)
                self.assertIn("1/3 REVIEWING", self.cli("review", "list")[1])
            finally:
                release.set()
            self.assertEqual(first.result(), 0)
        self.client = mod.HerdrClient(runner=self.fake.runner)
        self.assertEqual(self.assign("blocking", "after-clear")[0], 2)
        self.assertEqual(list(self.row()["assignments"]), ["review-1"])

    def test_binding_alias_guard_and_optional_advisory(self) -> None:
        self.assertEqual(self.cli("review", "bind", "reviewer")[0], 0)
        for pane in ("reviewer", "w1:p1"):
            self.assertEqual(self.cli("dispatch", pane, "--task", "plain", "--prompt", "x", "--force", "--dry-run")[0], 2)
            self.assertEqual(self.cli("resume", pane, "--dry-run")[0], 2)
        self.assertEqual(self.open("--advisory", "advisor")[0], 0)
        self.assertEqual(self.assign("blocking", "wrong-reviewer", pane="advisor")[0], 2)
        self.assertEqual(self.assign("advisory", "wrong-advisor", pane="reviewer")[0], 2)
        self.assertEqual(self.assign("advisory", "advice")[0], 0)
        self.assertEqual(self.assign("advisory", "extra-advice")[0], 2)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "pass")
        self.assertEqual(self.row()["phase"], "ACCEPTED")
        self.assertFalse((self.orch / "reports/advice.md").exists())

    def test_dry_run_header_no_writes_and_queued_no_wakeup(self) -> None:
        self.assertEqual(self.open()[0], 0)
        state = self.registry.read_bytes()
        status, prompt = self.assign("blocking", "review-1", "--dry-run")
        self.assertEqual(status, 0, prompt)
        self.assertIn(f"role: blocking | review_round: 1 | SHA: {self.initial}", prompt)
        self.assertIn("# Review\n", prompt)
        self.assertIn("R1: report only in-scope", prompt)
        self.assertNotIn("R2+:", prompt)
        self.assertNotIn("Advisory:", prompt)
        self.assertNotIn("Initial SHA:", prompt)
        self.assertNotIn("Previous reviewed SHA:", prompt)
        self.assertNotIn("Frozen IDs:", prompt)
        self.assertNotIn("Report: ", prompt)
        self.assertIn(str(self.orch / "reports/review-1.md"), prompt)
        self.assertFalse((self.orch / "tasks.json").exists())
        self.assertEqual(self.fake.prompt_commands, [])
        watcher = mod.OrchWatcher(self.client, self.orch, workers=["reviewer"])
        self.assertEqual([*watcher.poll_once(now=1), *watcher.poll_once(now=100000)], [])
        self.assertEqual(self.registry.read_bytes(), state)
        status, prompt = self.cli("dispatch", "coder", "--task", "normal", "--prompt", "x", "--dry-run")
        self.assertEqual(status, 0, prompt)
        self.assertNotIn("review_round", prompt)

    def test_preflight_and_failed_send_keep_only_uncertain_reservations(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.fake.agents[0]["agent_status"] = "working"
        self.assertEqual(self.assign("blocking", "busy", "--force")[0], 3)
        self.assertNotEqual(self.assign("blocking", "missing", pane="missing")[0], 0)
        self.assertEqual(self.row()["round"], 0)
        self.assertEqual(self.fake.prompt_commands, [])
        self.fake.agents[0]["agent_status"] = "idle"
        for code in ("binary_not_found", "prompt_too_large", "not_found"):
            self.fake.prompt_error = {"code": code, "message": code}
            self.assertNotEqual(self.assign("blocking", code)[0], 0)
            self.assertEqual(self.row()["phase"], "READY")
            self.assertEqual(self.row()["round"], 0)
            self.assertNotIn(code, mod.load_tasks(self.orch))
        self.fake.prompt_error = {"code": "agent_prompt_stalled", "message": "no activity"}
        self.assertEqual(self.assign("blocking", "uncertain")[0], 4)
        self.assertEqual(self.row()["round"], 1)
        self.assertIn("uncertain", mod.load_tasks(self.orch))
        self.assertEqual(self.assign("blocking", "resend")[0], 2)
        self.assertEqual(self.record("uncertain", "unavailable")[0], 0)
        self.assertEqual(self.row()["phase"], "ACCEPTED_WITH_RISKS")
        self.assertEqual(self.row()["flags"], ["REVIEW_UNAVAILABLE"])

    def test_crash_after_reservation_recovers_from_fresh_report_only(self) -> None:
        self.assertEqual(self.open()[0], 0)
        with mock.patch.object(mod, "mutate_tasks", side_effect=RuntimeError("interrupted write")):
            with self.assertRaisesRegex(RuntimeError, "interrupted write"):
                self.assign("blocking", "interrupted")
        self.assertEqual(self.row()["round"], 1)
        self.assertFalse((self.orch / "tasks.json").exists())
        self.assertEqual(self.record("interrupted", "pass")[0], 2)
        report = self.report("interrupted")
        os.utime(report, (0, 0))
        self.assertEqual(self.record("interrupted", "pass")[0], 2)
        self.verdict("interrupted", "pass")
        self.assertEqual(self.row()["selected"], self.initial)

    def test_gated_ids_not_reused_and_tasks_schema_unchanged(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.report("old-report")
        self.assertEqual(self.assign("blocking", "old-report")[0], 2)
        self.assertEqual(self.cli("dispatch", "coder", "--task", "plain", "--prompt", "x")[0], 0)
        self.assertEqual(self.assign("blocking", "plain")[0], 2)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        tasks = mod.load_tasks(self.orch)
        self.assertEqual(set(tasks), {"plain", "review-1"})
        self.assertEqual(tasks["plain"].keys(), tasks["review-1"].keys())
        self.assertEqual(self.cli("dispatch", "coder", "--task", "review-1", "--prompt", "x", "--force")[0], 2)
        self.verdict("review-1", "fail", "--open-ids", "H1")
        self.assertEqual(self.assign("fix", "review-1")[0], 2)

    def test_unsupported_delta_and_unreviewed_fix_not_accepted(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "fail", "--open-ids", "H1")
        self.fix_after_failure()
        self.assertEqual(self.row()["selected"], "")
        fix_prompt = self.fake.prompts[-1][1]
        self.assertIn("# Review Fix\n", fix_prompt)
        self.assertNotIn("Prev:", fix_prompt)
        self.assertIn("Open: H1", fix_prompt)
        self.assertIn(f"Prior: {(self.orch / 'reports/review-1.md').as_posix()}", fix_prompt)
        self.assertEqual(self.assign("blocking", "review-2")[0], 0)
        r2_prompt = self.fake.prompts[-1][1]
        self.assertIn("R2+:", r2_prompt)
        self.assertNotIn("R1: report only", r2_prompt)
        self.assertNotIn("Advisory:", r2_prompt)
        self.assertIn(f"Prev: {self.initial}", r2_prompt)
        self.assertIn("Frozen: H1", r2_prompt)
        self.assertIn(f"Prior: {(self.orch / 'reports/review-1.md').as_posix()}", r2_prompt)
        self.assertNotIn("R1: /", r2_prompt)
        self.report("review-2")
        self.assertEqual(self.record("review-2", "fail", "--open-ids", "new-fault")[0], 2)
        self.assertEqual(self.record("review-2", "pass", "--sha", self.initial, "--fixed-ids", "H1")[0], 2)
        self.assertEqual(self.record("review-2", "unavailable")[0], 0)
        self.assertEqual(self.row()["selected"], self.initial)
        self.assertIn("UNVERIFIED_FIX_DIFF", self.row()["flags"])

    def test_critical_needs_explicit_verification_and_delta_can_escalate(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "fail", "--critical-ids", "C1")
        self.fix_after_failure()
        self.assertEqual(self.assign("blocking", "review-2")[0], 0)
        self.report("review-2")
        self.assertEqual(self.record("review-2", "pass")[0], 2)
        self.assertEqual(self.row()["critical_ids"], ["C1"])
        self.assertEqual(self.record("review-2", "fail", "--critical-ids", "D2-critical")[0], 0)
        self.assertEqual(self.row()["critical_ids"], ["C1", "D2-critical"])
        self.assertEqual(self.row()["phase"], "ESCALATED")
        self.assertEqual(self.assign("fix", "unearned-fix")[0], 2)

    def test_previously_fixed_critical_requires_verification_on_next_sha(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "fail", "--critical-ids", "C1", "--open-ids", "H1")
        self.fix_after_failure()
        self.assertEqual(self.assign("blocking", "review-2")[0], 0)
        self.verdict("review-2", "fail", "--fixed-ids", "C1,H1", "--open-ids", "D2-high")
        self.assertEqual(self.row()["critical_ids"], [])
        self.fix_after_failure("fix-2", "c" * 40)
        self.assertEqual(self.assign("blocking", "review-3")[0], 0)
        self.report("review-3")
        self.assertEqual(self.record("review-3", "pass", "--fixed-ids", "D2-high")[0], 2)
        self.assertEqual(self.record("review-3", "pass", "--fixed-ids", "C1,D2-high")[0], 0)
        self.assertEqual((self.row()["phase"], self.row()["selected"]), ("ACCEPTED", "c" * 40))

    def test_late_critical_escalates_and_replayed_records_cannot_undo_it(self) -> None:
        self.assertEqual(self.open("--advisory", "advisor")[0], 0)
        self.assertEqual(self.assign("advisory", "advice")[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "pass")
        self.verdict("advice", "critical", "--critical-ids", "C1")
        self.assertEqual(self.row()["phase"], "ESCALATED")
        self.assertEqual(self.record("advice", "critical", "--critical-ids", "C1")[0], 0)
        self.assertEqual(self.record("review-1", "pass")[0], 0)
        self.assertEqual(self.record("review-1", "fail", "--open-ids", "H1")[0], 2)
        self.assertEqual(self.row()["phase"], "ESCALATED")
        self.assertEqual(self.assign("fix", "closed-fix")[0], 2)
        self.assertIn("ESCALATED", self.cli("review", "list")[1])

    def test_critical_clears_selection_and_pending_work_can_settle(self) -> None:
        self.assertEqual(self.open("--advisory", "advisor")[0], 0)
        self.assertEqual(self.assign("advisory", "advice-1")[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "pass")
        self.verdict("advice-1", "critical", "--critical-ids", "C1")
        self.assertEqual((self.row()["phase"], self.row()["selected"]), ("ESCALATED", ""))

        for index, role in ((2, "blocking"), (3, "fix")):
            with self.subTest(role=role):
                unit = f"T-0{index}"
                self.gate = f"task.{unit}"
                self.assertEqual(self.cli("review", "open", self.gate, "--reviewer", "reviewer", "--advisory", "advisor",
                                          "--members", unit, "--sha", self.initial)[0], 0)
                advice, pending = f"advice-{index}", f"pending-{index}"
                self.assertEqual(self.assign("advisory", advice)[0], 0)
                if role == "fix":
                    self.assertEqual(self.assign("blocking", "pre-fix-review")[0], 0)
                    self.verdict("pre-fix-review", "fail", "--open-ids", "H1")
                self.assertEqual(self.assign(role, pending)[0], 0)
                self.verdict(advice, "critical", "--critical-ids", "C1")
                self.assertEqual(self.record(pending, "unavailable", "--fixed-ids", "C1")[0], 2)
                self.assertEqual(self.record(pending, "unavailable")[0], 0)
                self.assertEqual((self.row()["phase"], self.row()["round"], self.row()["critical_ids"]),
                                 ("ESCALATED", 1, ["C1"]))
        self.gate = "task.T-04"
        self.assertEqual(self.cli("review", "open", self.gate, "--reviewer", "reviewer", "--members", "T-04",
                                  "--sha", self.initial)[0], 0)
        self.assertEqual(self.assign("blocking", "unrelated-review")[0], 0)
        self.verdict("unrelated-review", "fail", "--open-ids", "H1")
        self.assertEqual(self.assign("fix", "unrelated-fix")[0], 0)

    def test_bound_working_panes_allow_gate_open_and_dispatch_preview(self) -> None:
        self.assertEqual(self.open("--advisory", "advisor")[0], 0)
        self.assertEqual(self.assign("advisory", "advice")[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "pass")
        for agent in self.fake.agents:
            agent["agent_status"] = "working"
        self.gate = "task.T-02"
        self.assertEqual(self.cli("review", "open", self.gate, "--reviewer", "w1:p1", "--advisory", "advisor",
                                  "--members", "T-02", "--sha", self.initial)[0], 0)
        self.assertEqual(self.cli("review", "open", "task.T-03", "--reviewer", "coder", "--members", "T-03",
                                  "--sha", self.initial)[0], 3)
        state = self.registry.read_bytes()
        tasks = mod.load_tasks(self.orch)
        self.assertEqual(self.cli("dispatch", "coder", "--task", "plain", "--prompt", "x", "--dry-run")[0], 0)
        self.assertEqual(self.assign("blocking", "preview", "--dry-run")[0], 0)
        self.assertEqual(self.assign("blocking", "live", "--force")[0], 3)
        self.assertEqual(self.registry.read_bytes(), state)
        self.assertEqual(mod.load_tasks(self.orch), tasks)

    def test_unavailable_delta_checks_criticals_on_reviewed_fallback(self) -> None:
        self.assertEqual(self.open()[0], 0)
        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "fail", "--critical-ids", "C1", "--open-ids", "H1")
        self.fix_after_failure()
        self.assertEqual(self.assign("blocking", "review-2")[0], 0)
        self.verdict("review-2", "fail", "--fixed-ids", "C1,H1", "--open-ids", "D2-H1")
        self.fix_after_failure("fix-2", "c" * 40)
        self.assertEqual(self.assign("blocking", "review-3")[0], 0)
        self.assertEqual(self.record("review-3", "unavailable")[0], 0)
        row = self.row()
        self.assertEqual((row["phase"], row["selected"], row["critical_ids"]), ("ACCEPTED_WITH_RISKS", self.fixed, []))
        self.assertEqual(row["open_ids"], ["D2-H1"])
        self.assertEqual(row["flags"], ["REVIEW_UNAVAILABLE", "UNVERIFIED_FIX_DIFF"])

    def test_review_prompt_section_filtering_and_header_pruning(self) -> None:
        self.assertEqual(self.open("--advisory", "advisor")[0], 0)
        status, adv_prompt = self.assign("advisory", "adv-1", "--dry-run", pane="advisor")
        self.assertEqual(status, 0, adv_prompt)
        self.assertIn("Advisory: in-scope notes", adv_prompt)
        self.assertNotIn("R1: report only", adv_prompt)
        self.assertNotIn("R2+:", adv_prompt)
        self.assertNotIn("Open:", adv_prompt)
        self.assertNotIn("Prior:", adv_prompt)

        self.assertEqual(self.assign("blocking", "review-1")[0], 0)
        self.verdict("review-1", "fail", "--critical-ids", "C1", "--open-ids", "H1")
        self.fix_after_failure()
        self.assertEqual(self.assign("blocking", "review-2")[0], 0)
        r2_prompt = self.fake.prompts[-1][1]
        self.assertIn("Verify Critical: C1", r2_prompt)
        self.assertIn(f"Prior: {(self.orch / 'reports/review-1.md').as_posix()}", r2_prompt)
        self.assertNotIn("R1: /", r2_prompt)
        self.verdict("review-2", "fail", "--fixed-ids", "C1,H1", "--open-ids", "D2-H1")
        self.fix_after_failure("fix-2", "c" * 40)
        self.assertEqual(self.assign("blocking", "review-3")[0], 0)
        r3_prompt = self.fake.prompts[-1][1]
        self.assertIn(
            f"R1: {(self.orch / 'reports/review-1.md').as_posix()} | Prior: {(self.orch / 'reports/review-2.md').as_posix()}",
            r3_prompt,
        )
        self.assertEqual(mod._select_review_sections("Plain fallback", "blocking", 2), "Plain fallback")

    def test_corrupt_registry_and_unmounted_gated_operations_fail_closed(self) -> None:
        missing = self.orch.parent / "unmounted"
        self.assertEqual(self.cli("review", "list", machine="remote", orch=missing)[0], 2)
        self.assertEqual(self.cli(*self.dispatch_args("blocking", "review-1"), machine="remote", orch=missing)[0], 2)
        self.assertEqual(self.cli("dispatch", "coder", "--task", "plain", "--prompt", "x", machine="remote", orch=missing)[0], 0)
        self.assertFalse(missing.exists())
        for invalid in ("not-json", "{}", '{"reviewers": [], "gates": {"task.T-01": {}}}'):
            self.registry.write_text(invalid, encoding="utf-8")
            self.assertEqual(self.cli("dispatch", "coder", "--task", "normal", "--prompt", "x", "--dry-run")[0], 2)
            self.assertEqual(self.cli("review", "list")[0], 2)
        self.assertFalse((self.orch / "tasks.json").exists())

    def test_review_state_and_report_fixture_limits(self) -> None:
        state = (self.orch / "STATE.md").read_text(encoding="utf-8")
        for template in (state, mod.DEFAULT_STATE_TEMPLATE):
            self.assertLessEqual(len(template.splitlines()), 100)
            for token in ("## Review Gates", "## Known Risks", "0/3", "Cap reason"):
                self.assertIn(token, template)
        report = (SCRIPT_PATH.parent.parent / "references/report-template.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(report.splitlines()), 30)
        self.assertIn("Review verdict: PASS | FAIL | ADVISORY", report)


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
