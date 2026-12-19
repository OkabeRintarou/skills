#!/usr/bin/env python3
"""Zero-token Herdr multi-pane orchestration helper & watcher.

Monitors worker agent panes via `herdr` CLI JSON API (0 LLM tokens while waiting),
detects completion / blocked / stall / report-update transitions, and prints or
delivers a compact event digest to a stateless Manager pane backed by `.orch/STATE.md`.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

_MARKER_PREFIX = r"^\s*(?:[•●⏺◦∙]\s*)?[`*]*"
TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
DONE_RE = re.compile(_MARKER_PREFIX + r"DONE\s+([A-Za-z0-9][A-Za-z0-9._-]*)[`*]*(?::\s*(.*))?$")
BLOCKED_RE = re.compile(_MARKER_PREFIX + r"BLOCKED\s+([A-Za-z0-9][A-Za-z0-9._-]*)[`*]*:\s*(.+)$")
_PLACEHOLDER_RE = re.compile(r"<[^>]+>")
_BOX_END_RE = re.compile(r"[│┃║▐█]+\s*$")
_RULE_RE = re.compile(r"^[─═]{3,}$")
_BLOCKER_RE = re.compile(r"esc to cancel|enter to (?:select|confirm)|\[y/n\]|↑/↓ to navigate", re.I)
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?(?:ms|s|m|h)\b")
_BYTES_RE = re.compile(r"\b\d+(?:\.\d+)?\s?[KMG]?i?B\b", re.I)
_TOKENS_RE = re.compile(r"[↑↓]\s*[\d.,]+k?\s*tokens", re.I)
_INTERRUPT_HINT_RE = re.compile(r"(?:esc\s+)?(?:esc|ctrl\+c)(?:\s+to)?\s+interrupt", re.I)
_FINGERPRINT_DROP_RE = re.compile(r"[\W_]+", re.UNICODE)

# Herdr's detection manifests (copilot/codex/claude) match these phrases ANYWHERE in recent output.
# Text pasted into the Manager (wakeup digests) must never contain them, otherwise Herdr misreports
# the Manager as working/blocked for as long as the text stays on screen and wakeups stall.
_UI_TRIGGER_SUBS = [
    (re.compile(r"↑/↓(?:\s+to\s+navigate)?", re.I), ""),
    (re.compile(r"\b(?:enter|tab|ctrl\+[a-z])\s+(?:to\s+)?(?:select|confirm|submit|accept|amend|explain)\b", re.I), ""),
    (re.compile(r"\besc(?:\s+again)?(?:\s+to)?\s+(?:cancel|interrupt|stop)\b", re.I), "Escape"),
    (re.compile(r"\b(?:do you want to|would you like to)\b", re.I), "asks to"),
    (re.compile(r"\[y/n\]", re.I), "(y or n)"),
    (re.compile(r"\byes \(y\)", re.I), "yes/y"),
    (re.compile(r"\bwaiting for permission\b", re.I), "awaiting approval"),
    (re.compile(r"\bbash command\b", re.I), "shell command"),
    (re.compile(r"\bbash\(", re.I), "bash ("),
    (re.compile(r"\bcontains expansion\b", re.I), "has expansion"),
]
_DIALOG_EDGE_RE = re.compile(r"^[\s│║|╭╰╮╯]+|[\s│║|╭╰╮╯]+$")
_BOX_ONLY_RE = re.compile(r"^[\s│║|╭╰╮╯─═┄┈�]*$")
_UI_HINT_LINE_RE = re.compile(r"↑/↓|\b(?:enter|esc)\s+(?:again\s+)?(?:to\s+)?(?:select|confirm|cancel|navigate)\b", re.I)
_OPTION_LINE_RE = re.compile(r"^(?:[❯›>]\s*)?\d+\.\s")
# A working agent shows one of these in its bottom status lines (Copilot "◉ Working · …",
# Codex "• Working (12s • esc to interrupt)", Claude "✻ … (esc to interrupt)"). Plain prose such as
# "worker-1 is working on T-01" must not count, or a misdetected Manager would never be woken.
_WORKING_FOOTER_RE = re.compile(r"\b(?:esc|ctrl\+c)\b.{0,24}\b(?:interrupt|cancel)\b|^\W*Working\s*[·(]", re.I)


def sanitize_for_agent_ui(text: str) -> str:
    """Neutralize phrases that Herdr would treat as live working/blocked UI in the receiving pane."""
    for pattern, repl in _UI_TRIGGER_SUBS:
        text = pattern.sub(repl, text)
    return text


def normalize_pane_text(text: str, status: str | None = None) -> list[str]:
    """Remove known bottom composer chrome while preserving in-body prompts/dialogs."""
    lines = [_BOX_END_RE.sub("", line.replace("\xa0", " ")).rstrip() for line in text.splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    if status == "blocked":
        return lines
    recent = [i for i, line in enumerate(lines) if line.strip()][-8:]
    composer_start: int | None = None
    for i in reversed(recent):
        # Copilot: cwd, rule, composer, rule, footer. The paired rules distinguish
        # the composer from an in-body "❯ Thought for 4s" line.
        if (i + 2 < len(lines) and _RULE_RE.fullmatch(lines[i].strip())
                and lines[i + 1].lstrip().startswith("❯")
                and _RULE_RE.fullmatch(lines[i + 2].strip())):
            above = lines[i - 1].lstrip() if i else ""
            composer_start = i - 1 if i and (
                "[⎇ " in above or "Session:" in above or "Run on:" in above
                or above.startswith(("~/", "/"))
            ) else i
            break
        # Codex placeholders and drafts vary; the following footer identifies
        # a bottom composer rather than an in-body user prompt.
        if re.match(r"^›\s+", lines[i].lstrip()) and any(
            line.lstrip().startswith("← for agents") or "? for shortcuts" in line
            or re.search(r"·\s*(?:~/|/)", line)
            for line in lines[i + 1:]
        ):
            composer_start = i
            break
    if composer_start is not None:
        lines = lines[:composer_start]
    elif status not in ("idle", "done") and any(_BLOCKER_RE.search(lines[i]) for i in recent):
        return lines
    while lines and (not lines[-1].strip() or _RULE_RE.fullmatch(lines[-1].strip())
                     or lines[-1].lstrip().startswith(("← for agents", "← open sidebar", "Worked for "))
                     or "Session:" in lines[-1] and "AIC" in lines[-1]):
        lines.pop()
    return lines


def output_fingerprint(text: str, status: str | None = None) -> str:
    """Fingerprint substantive output, ignoring TUI spinners, timers and counters."""
    kept = []
    for line in normalize_pane_text(text, status):
        line = _DURATION_RE.sub("", line)
        line = _BYTES_RE.sub("", line)
        line = _TOKENS_RE.sub("", line)
        line = _INTERRUPT_HINT_RE.sub("", line)
        line = re.sub(r"Session:.*?AIC", "", line, flags=re.I)
        kept.append(_FINGERPRINT_DROP_RE.sub("", line))
    return hashlib.sha1("\n".join(k for k in kept if k).encode("utf-8")).hexdigest()

def resolve_cli_command() -> str:
    """Prefer `herdr-orch-watch` if on PATH; otherwise return absolute script path."""
    if shutil.which("herdr-orch-watch"):
        return "herdr-orch-watch"
    return str(Path(__file__).resolve())

DEFAULT_STATE_TEMPLATE = """# Orchestration State

> Manager planning state; the helper tracks dispatches in `.orch/tasks.json`. Keep under 100 lines.

## Goal
- Objective: <GOAL>
- Phase / Batch: Batch 1
- Updated: <UPDATED>

## Panes
| Name | Pane ID | Role | Model | Worktree / Branch | Status | Current Task |
| --- | --- | --- | --- | --- | --- | --- |
| manager | - | orchestrator | light | main | active | - |
| watcher | - | watcher | - | main | stopped | - |

## Task Board
- [ ] T-01: <concise task title> (owner: -, depends: -)

## Review Gates
| Gate / unit | Candidate SHA | Blocking pane | review_round/cap | Cap reason | Phase | Report / open IDs |
| --- | --- | --- | --- | --- | --- | --- |
| - | - | - | 0/3 | - | - | - |

## Known Risks
- None. Keep up to eight High/unverified summaries here; spill to `.orch/known-risks.md`. Keep open Criticals in Review Gates.

## Active Decisions & Constraints
- Keep `.orch/STATE.md` under 100 lines; store detailed task output in `.orch/reports/<task_id>.md`.
- Workers write <= 30-line reports and end with `DONE <task_id>` or `BLOCKED <task_id>: <reason>`.

## Next Action
1. Fill in the Pane table and Task Board, start the watcher, then dispatch T-01 via `<CLI> dispatch`.
"""

WORKER_HANDOFF_SUFFIX = """---
[Handoff] Report (<=30L) -> `<REPORT_PATH>`: `Status: DONE|BLOCKED`, branch@SHA, Summary (1-3 bullets), Changed files, Verification (cmd: PASS/FAIL), Risks.
End FINAL assistant message (not shell/tool output) with a standalone last line: `DONE <TASK_ID>` or `BLOCKED <TASK_ID>: <reason>`. Keep terminal reply brief."""


def render_reference(name: str, fallback: str, substitutions: dict[str, str]) -> str:
    path = Path(__file__).resolve().parent.parent / "references" / name
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        content = fallback
    for key, value in substitutions.items():
        content = content.replace(key, value)
    return content


class HerdrError(RuntimeError):
    """Raised when a `herdr` CLI invocation fails."""

    def __init__(self, message: str, code: str | None = None, returncode: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.returncode = returncode


@dataclasses.dataclass
class AgentSnapshot:
    pane_id: str
    workspace_id: str
    tab_id: str
    name: str | None
    kind: str | None
    status: str
    completion_seq: int | None
    state_change_seq: int
    revision: int
    cwd: str | None = None

    @property
    def label(self) -> str:
        return self.name or self.pane_id

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AgentSnapshot":
        return cls(
            pane_id=str(raw.get("pane_id", "")),
            workspace_id=str(raw.get("workspace_id", "")),
            tab_id=str(raw.get("tab_id", "")),
            name=raw.get("name") or None,
            kind=raw.get("display_agent") or raw.get("agent") or None,
            status=str(raw.get("agent_status", "unknown")),
            completion_seq=raw.get("completion_seq"),
            state_change_seq=int(raw.get("state_change_seq") or 0),
            revision=int(raw.get("revision") or 0),
            cwd=raw.get("foreground_cwd") or raw.get("cwd") or None,
        )


@dataclasses.dataclass
class MarkerInfo:
    kind: str  # "DONE" or "BLOCKED"
    task_id: str
    detail: str = ""


@dataclasses.dataclass
class ReportSummary:
    path: Path
    lines: int
    status_line: str = ""
    headline: str = ""


@dataclasses.dataclass
class WatchEvent:
    timestamp: str
    kind: str  # "completed", "blocked", "stalled", "exited", "report_updated"
    target: str
    pane_id: str
    prev_status: str | None
    status: str
    marker: MarkerInfo | None = None
    report: ReportSummary | None = None
    tail_excerpt: list[str] = dataclasses.field(default_factory=list)
    note: str = ""
    task_id: str | None = None  # settled durable task to acknowledge after delivery
    task_dispatched_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "kind": self.kind,
            "target": self.target,
            "pane_id": self.pane_id,
            "prev_status": self.prev_status,
            "status": self.status,
            "marker": dataclasses.asdict(self.marker) if self.marker else None,
            "report": {
                "path": str(self.report.path),
                "lines": self.report.lines,
                "status_line": self.report.status_line,
                "headline": self.report.headline,
            }
            if self.report
            else None,
            "tail_excerpt": self.tail_excerpt,
            "note": self.note,
            "task_id": self.task_id,
            "task_dispatched_at": self.task_dispatched_at,
        }


Runner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


def default_runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class HerdrClient:
    """Thin wrapper around the `herdr` CLI JSON API."""

    def __init__(
        self,
        binary: str = "herdr",
        session: str | None = None,
        machine: str | None = None,
        timeout: float = 15.0,
        runner: Runner = default_runner,
    ) -> None:
        self.binary = binary
        self.session = session
        self.machine = machine
        self.timeout = timeout
        self.runner = runner

    def _base_cmd(self) -> list[str]:
        cmd = [self.binary]
        if self.machine:
            cmd.extend(["--machine", self.machine])
        elif self.session:
            cmd.extend(["--session", self.session])
        return cmd

    def _run_text(self, args: Sequence[str], timeout: float | None = None) -> str:
        cmd = self._base_cmd() + list(args)
        try:
            proc = self.runner(cmd, self.timeout if timeout is None else timeout)
        except FileNotFoundError as exc:
            raise HerdrError(f"`{self.binary}` binary not found in PATH", code="binary_not_found") from exc
        except subprocess.TimeoutExpired as exc:
            raise HerdrError(f"herdr command timed out: {' '.join(args)}", code="timeout") from exc
        except OSError as exc:
            raise HerdrError(f"cannot run herdr: {exc}", code="os_error") from exc

        if proc.returncode != 0:
            err_text = (proc.stderr or proc.stdout or "").strip()
            code: str | None = None
            msg = err_text or f"herdr exited with status {proc.returncode}"
            if err_text.startswith("{"):
                try:
                    parsed = json.loads(err_text)
                    err_obj = parsed.get("error") if isinstance(parsed, dict) else None
                    if isinstance(err_obj, dict):
                        code = err_obj.get("code")
                        msg = err_obj.get("message") or msg
                except json.JSONDecodeError:
                    pass
            raise HerdrError(msg, code=code, returncode=proc.returncode)
        return proc.stdout or ""

    def _run_json(self, args: Sequence[str]) -> dict[str, Any]:
        raw = self._run_text(args).strip()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HerdrError(f"Invalid JSON from herdr {' '.join(args)}: {raw[:160]}") from exc

    def list_agents(self) -> list[AgentSnapshot]:
        data = self._run_json(["agent", "list"])
        result = data.get("result") if isinstance(data, dict) else None
        agents_raw = result.get("agents", []) if isinstance(result, dict) else []
        return [AgentSnapshot.from_dict(item) for item in agents_raw if isinstance(item, dict)]

    def get_agent(self, target: str) -> AgentSnapshot:
        data = self._run_json(["agent", "get", target])
        result = data.get("result") if isinstance(data, dict) else None
        agent_raw = result.get("agent") if isinstance(result, dict) else None
        if not isinstance(agent_raw, dict):
            raise HerdrError(f"Unexpected `agent get` payload for {target}")
        return AgentSnapshot.from_dict(agent_raw)

    def read_agent(
        self,
        target: str,
        lines: int = 30,
        source: str = "recent-unwrapped",
        fmt: str | None = None,
    ) -> str:
        # `herdr agent read` prints raw terminal text (not JSON); accept a JSON envelope too.
        args = ["agent", "read", target, "--source", source]
        if source != "visible":
            args.extend(["--lines", str(lines)])
        if fmt:
            args.extend(["--format", fmt])
        try:
            raw = self._run_text(args)
        except HerdrError as exc:
            if source != "visible" and exc.code == "agent_not_idle":
                return self.read_agent(target, source="visible", fmt=fmt)
            raise
        if raw.lstrip().startswith("{"):
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                return raw
            result = data.get("result") if isinstance(data, dict) else None
            if isinstance(result, dict):
                read_obj = result.get("read")
                if isinstance(read_obj, dict) and isinstance(read_obj.get("text"), str):
                    return read_obj["text"]
                if isinstance(result.get("text"), str):
                    return result["text"]
        return raw

    def prompt_agent(self, target: str, text: str, verify: bool = True) -> dict[str, Any]:
        if len(text.encode("utf-8")) > 120 * 1024:
            raise HerdrError("prompt exceeds 120 KiB; send a short prompt referencing a file", code="prompt_too_large", returncode=2)
        args = ["agent", "prompt", target, text]
        if verify:
            args += ["--wait", "--until", "working", "--until", "blocked", "--until", "done", "--until", "idle", "--timeout", "15000"]
        try:
            raw = self._run_text(args, timeout=max(self.timeout, 25.0) if verify else None).strip()
        except HerdrError as exc:
            if verify and exc.code in ("agent_prompt_stalled", "timeout"):
                raise HerdrError(
                    f"prompt may have been swallowed; inspect with `herdr agent read {target} --source visible` ({exc})",
                    code=exc.code, returncode=4,
                ) from exc
            raise
        return json.loads(raw) if raw else {}

    def get_pane(self, pane_id: str) -> dict[str, Any]:
        data = self._run_json(["pane", "get", pane_id])
        pane = (data.get("result") or {}).get("pane") if isinstance(data, dict) else None
        if not isinstance(pane, dict):
            raise HerdrError(f"Unexpected `pane get` payload for {pane_id}")
        return pane

    def list_panes(self, workspace: str | None = None) -> list[dict[str, Any]]:
        args = ["pane", "list"] + (["--workspace", workspace] if workspace else [])
        data = self._run_json(args)
        panes = (data.get("result") or {}).get("panes") if isinstance(data, dict) else None
        return [p for p in panes or [] if isinstance(p, dict)]

    def pane_process_info(self, pane_id: str) -> dict[str, Any]:
        data = self._run_json(["pane", "process-info", "--pane", pane_id])
        info = (data.get("result") or {}).get("process_info") if isinstance(data, dict) else None
        if not isinstance(info, dict):
            raise HerdrError(f"Unexpected `pane process-info` payload for {pane_id}")
        return info

    def create_tab(self, workspace: str, cwd: str, label: str) -> str:
        """Create a background tab and return its root pane ID."""
        args = ["tab", "create"] + (["--workspace", workspace] if workspace else [])
        data = self._run_json(args + ["--cwd", cwd, "--label", label, "--no-focus"])
        pane = (data.get("result") or {}).get("root_pane") if isinstance(data, dict) else None
        if not isinstance(pane, dict) or not pane.get("pane_id"):
            raise HerdrError("Unexpected `tab create` payload")
        return str(pane["pane_id"])

    def run_in_pane(self, pane_id: str, command: str) -> None:
        self._run_text(["pane", "run", pane_id, command])

    def rename_pane(self, pane_id: str, label: str) -> None:
        self._run_text(["pane", "rename", pane_id, label])

    def close_pane(self, pane_id: str) -> None:
        self._run_text(["pane", "close", pane_id])

    def start_agent(self, name: str, kind: str, pane_id: str, agent_args: Sequence[str], timeout_ms: int = 60000) -> None:
        args = ["agent", "start", name, "--kind", kind, "--pane", pane_id, "--timeout", str(timeout_ms)]
        if agent_args:
            args += ["--", *agent_args]
        self._run_text(args, timeout=timeout_ms / 1000 + 15)

    def send_keys(self, target: str, *keys: str) -> None:
        self._run_text(["agent", "send-keys", target, *keys])

    def send_text_to_pane(self, pane_id: str, text: str) -> None:
        self._run_text(["pane", "send-text", pane_id, text])

    def show_notification(
        self,
        title: str,
        body: str = "",
        sound: str = "request",
        position: str | None = None,
    ) -> None:
        args = ["notification", "show", title]
        if body:
            args.extend(["--body", body])
        if position:
            args.extend(["--position", position])
        if sound:
            args.extend(["--sound", sound])
        self._run_text(args)


def parse_terminal_marker(text: str, status: str | None = None) -> MarkerInfo | None:
    """Read a handoff marker only from the end of the visible assistant content."""
    lines = [line.strip() for line in normalize_pane_text(text, status) if line.strip()]
    for stripped in reversed(lines[-3:]):
        m_done = DONE_RE.match(stripped)
        if m_done and not _PLACEHOLDER_RE.search(stripped):
            return MarkerInfo(kind="DONE", task_id=m_done.group(1), detail=(m_done.group(2) or "").strip(" `*"))
        m_blk = BLOCKED_RE.match(stripped)
        if m_blk and not _PLACEHOLDER_RE.search(stripped):
            return MarkerInfo(kind="BLOCKED", task_id=m_blk.group(1), detail=(m_blk.group(2) or "").strip(" `*"))
    return None


def extract_tail_excerpt(text: str, max_lines: int = 4, max_chars: int = 160, status: str | None = None) -> list[str]:
    """Return the last few meaningful lines truncated for low token cost.

    Dialog box borders, navigation hints and (for blocked panes) numbered option lines are dropped
    so a blocked excerpt shows the actual question/command instead of `esc to cancel` chrome.
    """
    meaningful: list[str] = []
    for line in reversed(normalize_pane_text(text, status)):
        cleaned = _DIALOG_EDGE_RE.sub("", line).strip()
        if not cleaned or _RULE_RE.fullmatch(cleaned) or _BOX_ONLY_RE.fullmatch(cleaned):
            continue
        if _UI_HINT_LINE_RE.search(cleaned):
            continue
        if status == "blocked" and _OPTION_LINE_RE.match(cleaned):
            continue
        if len(cleaned) > max_chars:
            cleaned = cleaned[: max_chars - 1] + "…"
        meaningful.append(cleaned)
        if len(meaningful) >= max_lines:
            break
    meaningful.reverse()
    return meaningful


def inspect_report(reports_dir: Path, task_id: str) -> ReportSummary | None:
    """Summarize `.orch/reports/<task_id>.md` if it exists."""
    candidate = reports_dir / f"{task_id}.md"
    if not candidate.is_file():
        return None
    return summarize_report_file(candidate)


def summarize_report_file(path: Path) -> ReportSummary:
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ReportSummary(path=path, lines=0)
    lines = content.splitlines()
    status_line = ""
    headline = ""
    in_summary = False
    for raw in lines:
        s = raw.strip()
        status_match = re.match(r"^[-*]?\s*\**Status\**\s*:\s*(.*)$", s, re.I)
        if not status_line and status_match:
            status_line = status_match.group(1).strip()
        if re.match(r"^#{2,3}\s+summary\b", s, re.I):
            in_summary = True
            continue
        if in_summary:
            if re.match(r"^#{2,3}\s", s):
                in_summary = False
            elif not headline:
                bullet = re.match(r"^(?:[-*]|\d+\.)\s+(.+)$", s)
                if bullet:
                    headline = bullet.group(1).strip()[:120]
    if not headline:
        for raw in lines:
            s = raw.strip()
            if s and not s.startswith("#") and not re.match(r"^[-*]?\s*\**Status\**\s*:", s, re.I):
                headline = s[:120]
                break
    return ReportSummary(path=path, lines=len(lines), status_line=status_line, headline=headline)


def scan_reports(reports_dir: Path) -> dict[str, int]:
    """Return mapping of report filename -> mtime_ns."""
    if not reports_dir.is_dir():
        return {}
    found: dict[str, int] = {}
    for entry in reports_dir.iterdir():
        if entry.is_file() and entry.suffix == ".md":
            try:
                found[entry.name] = entry.stat().st_mtime_ns
            except OSError:
                continue
    return found


def build_worker_prompt(prompt: str, task_id: str, reports_dir: Path) -> str:
    report_path = (reports_dir / f"{task_id}.md").as_posix()
    suffix = render_reference("worker-prompt-suffix.md", WORKER_HANDOFF_SUFFIX,
                              {"<TASK_ID>": task_id, "<REPORT_PATH>": report_path})
    return f"{prompt.rstrip()}\n\n{suffix}\n"


def format_event_digest(events: Sequence[WatchEvent], state_path: Path, hint: str = "") -> str:
    """Format at most ten event lines for a Manager wakeup."""
    lines = [f"[orch-watch] {len(events)} event(s) — state: {state_path.as_posix()}"]
    for ev in events[:10]:
        parts = [f"- {ev.kind.upper()} {ev.target} ({ev.pane_id})", ev.status]
        if ev.marker:
            marker_txt = f"{ev.marker.kind} {ev.marker.task_id}"
            if ev.marker.detail:
                marker_txt += f": {ev.marker.detail[:80]}"
            parts.append(marker_txt)
        if ev.report:
            rep = f"report={ev.report.path.as_posix()} ({ev.report.lines}L)"
            if ev.report.headline:
                rep += f" '{ev.report.headline[:70]}'"
            parts.append(rep)
        if ev.note:
            parts.append(ev.note)
        if ev.kind in ("blocked", "stalled") and ev.tail_excerpt:
            parts.append("tail: " + " // ".join(ev.tail_excerpt[-3:]))
        lines.append(" | ".join(parts))
    if len(events) > 10:
        lines.append(f"… +{len(events) - 10} more (see events.log)")
    if hint:
        lines.append(hint)
    lines.append(
        "Next (orch-manager): if cleared, read STATE.md first; read listed report(s) only, update STATE.md, advance Next Action."
    )
    return sanitize_for_agent_ui("\n".join(lines))


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_tasks(orch_dir: Path) -> dict[str, dict[str, Any]]:
    path = orch_dir / "tasks.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HerdrError(f"cannot read {path}: {exc}", code="tasks_error") from exc
    if not isinstance(data, dict):
        raise HerdrError(f"invalid task registry {path}", code="tasks_error")
    return data


def mutate_tasks(orch_dir: Path, change: Callable[[dict[str, dict[str, Any]]], None]) -> None:
    """Serialize updates with flock and replace tasks.json atomically."""
    if not orch_dir.is_dir():
        orch_dir.mkdir(parents=True, exist_ok=True)
    with (orch_dir / "tasks.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tasks = load_tasks(orch_dir)
        change(tasks)
        fd, tmp = tempfile.mkstemp(prefix=".tasks-", suffix=".json", dir=orch_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(tasks, out, ensure_ascii=False, indent=2)
                out.write("\n")
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, orch_dir / "tasks.json")
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def ack_task_events(orch_dir: Path, events: Sequence[WatchEvent]) -> None:
    versions = {(event.task_id, event.task_dispatched_at) for event in events if event.task_id}
    if not versions:
        return
    def change(tasks: dict[str, dict[str, Any]]) -> None:
        for task_id, dispatched_at in versions:
            entry = tasks.get(task_id)
            if (entry and entry.get("dispatched_at") == dispatched_at
                and entry.get("state") in ("completed", "blocked", "exited")
                and not entry.get("acked_at")):
                entry["acked_at"] = time.time()
    mutate_tasks(orch_dir, change)


@dataclasses.dataclass
class _TrackedWorker:
    snapshot: AgentSnapshot
    last_progress_ts: float
    stalled_reported: bool = False
    output_hash: str | None = None
    last_probe_ts: float | None = None
    saw_working: bool = False
    last_completion_seq: int | None = None


class OrchWatcher:
    """Stateful (in-memory) 0-token watcher over Herdr worker agents and `.orch/reports`."""

    def __init__(
        self,
        client: HerdrClient,
        orch_dir: Path,
        workers: Sequence[str] | None = None,
        workspace: str | None = None,
        exclude_targets: Iterable[str] = (),
        tail_lines: int = 30,
        stall_sec: float = 600.0,
        probe_sec: float | None = None,
        emit_initial_blocked: bool = True,
        emit_initial_done: bool = False,
        task_features: bool = True,
    ) -> None:
        self.client = client
        self.orch_dir = orch_dir
        self.reports_dir = orch_dir / "reports"
        self.workers = [w.strip() for w in (workers or []) if w.strip()]
        self.workspace = workspace
        self.exclude_targets = {e.strip() for e in exclude_targets if e and e.strip()}
        self.tail_lines = tail_lines
        self.stall_sec = stall_sec
        # Herdr's `revision` does not change with terminal output, so progress is detected by
        # periodically fingerprinting the pane tail of working agents.
        self.probe_sec = probe_sec if probe_sec is not None else max(1.0, min(60.0, stall_sec / 4))
        self.emit_initial_blocked = emit_initial_blocked
        self.emit_initial_done = emit_initial_done
        self.task_features = task_features

        self._initialized = False
        self._tracked: dict[str, _TrackedWorker] = {}
        self._reports_mtime: dict[str, int] = {}
        self._inflight_tasks: set[tuple[str, float | None]] = set()

    def select_workers(self, agents: Sequence[AgentSnapshot]) -> list[AgentSnapshot]:
        selected: list[AgentSnapshot] = []
        wanted = set(self.workers)
        for a in agents:
            if self.workspace and a.workspace_id != self.workspace:
                continue
            if a.pane_id in self.exclude_targets or (a.name and a.name in self.exclude_targets):
                continue
            if wanted and a.pane_id not in wanted and a.name not in wanted:
                continue
            selected.append(a)
        return selected

    def _enrich_from_pane(self, agent: AgentSnapshot, task_id: str | None = None) -> tuple[MarkerInfo | None, ReportSummary | None, list[str]]:
        try:
            text = self.client.read_agent(agent.pane_id, lines=self.tail_lines)
        except HerdrError:
            return None, None, []
        marker = parse_terminal_marker(text, agent.status)
        if marker and task_id and marker.task_id != task_id:
            marker = None
        report = inspect_report(self.reports_dir, marker.task_id) if marker else None
        tail = extract_tail_excerpt(text, status=agent.status)
        return marker, report, tail

    def _track(self, agent: AgentSnapshot, ts: float) -> _TrackedWorker:
        entry = _TrackedWorker(snapshot=agent, last_progress_ts=ts,
                               saw_working=agent.status == "working",
                               last_completion_seq=agent.completion_seq)
        self._tracked[agent.pane_id] = entry
        if self.stall_sec > 0 and agent.status == "working":
            self._probe_progress(agent, entry, ts, force=True)
        return entry

    def _probe_progress(self, agent: AgentSnapshot, entry: _TrackedWorker, ts: float, force: bool = False) -> None:
        """Refresh `last_progress_ts` when the working pane's output fingerprint changes."""
        if not force and entry.last_probe_ts is not None and (ts - entry.last_probe_ts) < self.probe_sec:
            return
        entry.last_probe_ts = ts
        try:
            text = self.client.read_agent(agent.pane_id, source="visible")
        except HerdrError:
            return
        fp = output_fingerprint(text, agent.status)
        if fp != entry.output_hash:
            if entry.output_hash is not None:
                entry.last_progress_ts = ts
                entry.stalled_reported = False
            entry.output_hash = fp

    def _stall_event(self, agent: AgentSnapshot, entry: _TrackedWorker, ts: float, iso: str,
                     task_id: str | None = None) -> WatchEvent | None:
        if self.stall_sec <= 0 or agent.status != "working" or entry.stalled_reported:
            return None
        self._probe_progress(agent, entry, ts)
        if ts - entry.last_progress_ts < self.stall_sec:
            return None
        self._probe_progress(agent, entry, ts, force=True)
        if ts - entry.last_progress_ts < self.stall_sec:
            return None
        entry.stalled_reported = True
        marker, report, tail = self._enrich_from_pane(agent, task_id)
        return WatchEvent(iso, "stalled", agent.label, agent.pane_id, entry.snapshot.status,
                          agent.status, marker, report, tail,
                          f"no terminal output change for {int(ts - entry.last_progress_ts)}s")

    @staticmethod
    def _task_matches(task: dict[str, Any], agent: AgentSnapshot) -> bool:
        if task.get("pane_id"):
            return task["pane_id"] == agent.pane_id
        return task.get("worker") in (agent.name, agent.pane_id)

    def _active_task(self, tasks: dict[str, dict[str, Any]], agent: AgentSnapshot) -> tuple[str, dict[str, Any]] | None:
        matching = [(task_id, task) for task_id, task in tasks.items()
                    if task.get("state") == "dispatched" and self._task_matches(task, agent)]
        return max(matching, key=lambda pair: pair[1].get("dispatched_at", 0)) if matching else None

    def _task_in_scope(self, task: dict[str, Any]) -> bool:
        if self.workers and task.get("worker") not in self.workers and task.get("pane_id") not in self.workers:
            return False
        if self.workspace and task.get("workspace_id") and task["workspace_id"] != self.workspace:
            return False
        if task.get("worker") in self.exclude_targets or task.get("pane_id") in self.exclude_targets:
            return False
        return True

    @staticmethod
    def _task_key(task_id: str, task: dict[str, Any]) -> tuple[str, float | None]:
        return task_id, task.get("dispatched_at")

    @staticmethod
    def _fresh_report(task: dict[str, Any]) -> ReportSummary | None:
        path = Path(task["report_path"])
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            return None
        if task.get("prev_report_mtime_ns") == mtime:
            return None
        return summarize_report_file(path)

    def _task_event(self, task_id: str, task: dict[str, Any], agent: AgentSnapshot,
                    entry: _TrackedWorker, iso: str, kind: str | None = None) -> WatchEvent:
        marker, _, tail = self._enrich_from_pane(agent, task_id)
        report = self._fresh_report(task)
        if kind is None:
            kind = "blocked" if (
                marker is not None and marker.kind == "BLOCKED" or
                report is not None and report.status_line.strip(" `*").upper().startswith("BLOCKED")
            ) else "completed"
        note = "" if marker or report else "no marker/report found"
        return WatchEvent(iso, kind, agent.label, agent.pane_id, entry.snapshot.status,
                          agent.status, marker, report, tail, note, task_id, task.get("dispatched_at"))

    def _settle_task(self, task_id: str, task: dict[str, Any], kind: str) -> bool:
        dispatched_at = task.get("dispatched_at")
        changed = False
        def change(tasks: dict[str, dict[str, Any]]) -> None:
            nonlocal changed
            current = tasks.get(task_id)
            if current and current.get("state") == "dispatched" and current.get("dispatched_at") == dispatched_at:
                current["state"] = kind
                current["acked_at"] = None
                changed = True
        mutate_tasks(self.orch_dir, change)
        if changed:
            task["state"] = kind
            self._inflight_tasks.add(self._task_key(task_id, task))
        return changed

    def poll_once(self, now: float | None = None) -> list[WatchEvent]:
        ts = time.monotonic() if now is None else now
        iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        all_agents = self.client.list_agents()
        agents = self.select_workers(all_agents)
        live_pane_ids = {agent.pane_id for agent in all_agents}
        current_by_pane = {agent.pane_id: agent for agent in agents}
        tasks = load_tasks(self.orch_dir) if self.task_features else {}
        current_reports = scan_reports(self.reports_dir) if self.task_features else {}
        events: list[WatchEvent] = []
        reported_files: set[str] = set()

        if self._initialized:
            for pane_id in list(self._tracked):
                if pane_id in current_by_pane:
                    continue
                if pane_id in live_pane_ids:
                    self._tracked.pop(pane_id)
                    continue
                previous = self._tracked.pop(pane_id)
                task_pair = self._active_task(tasks, previous.snapshot)
                if not task_pair and any(
                    task.get("pane_id") == pane_id and task.get("state") in ("completed", "blocked", "exited")
                    and not task.get("acked_at")
                    for task in tasks.values()
                ):
                    continue
                if task_pair and self._task_key(*task_pair) in self._inflight_tasks:
                    continue
                if task_pair and self._task_key(*task_pair) not in self._inflight_tasks:
                    task_id, task = task_pair
                    report = self._fresh_report(task)
                    event = WatchEvent(iso, "exited", previous.snapshot.label, pane_id,
                                       previous.snapshot.status, "exited", report=report,
                                       note="worker agent no longer present", task_id=task_id,
                                       task_dispatched_at=task.get("dispatched_at"))
                    if not self._settle_task(task_id, task, "exited"):
                        event.task_id = None
                        event.task_dispatched_at = None
                else:
                    event = WatchEvent(iso, "exited", previous.snapshot.label, pane_id,
                                       previous.snapshot.status, "exited",
                                       note="worker agent no longer present")
                events.append(event)

        # The pane may have closed between dispatch and the first watcher poll.
        for task_id, task in tasks.items():
            if (task.get("state") != "dispatched" or not task.get("pane_id")
                or task["pane_id"] in live_pane_ids or not self._task_in_scope(task)
                or self._task_key(task_id, task) in self._inflight_tasks):
                continue
            report = self._fresh_report(task)
            event = WatchEvent(iso, "exited", str(task.get("worker") or task["pane_id"]),
                               task["pane_id"], None, "exited", report=report,
                               note="worker pane absent after dispatch", task_id=task_id,
                               task_dispatched_at=task.get("dispatched_at"))
            if self._settle_task(task_id, task, "exited"):
                events.append(event)

        # A previous watcher may have settled a task but timed out before
        # notifying the Manager. Replay that unacknowledged event even when
        # the worker pane has since disappeared.
        for task_id, task in tasks.items():
            kind = task.get("state")
            if kind not in ("completed", "blocked", "exited") or task.get("acked_at") or self._task_key(task_id, task) in self._inflight_tasks:
                continue
            if not self._task_in_scope(task):
                continue
            if any(self._task_matches(task, agent) for agent in agents):
                continue
            report = self._fresh_report(task)
            events.append(WatchEvent(iso, kind, str(task.get("worker") or task.get("pane_id")),
                                     str(task.get("pane_id") or "-"), None, "exited",
                                     report=report, note="replaying undelivered task event; pane unavailable",
                                     task_id=task_id, task_dispatched_at=task.get("dispatched_at")))
            self._inflight_tasks.add(self._task_key(task_id, task))

        for agent in agents:
            previous_entry = self._tracked.get(agent.pane_id)
            new = previous_entry is None
            entry = previous_entry or self._track(agent, ts)
            prev = entry.snapshot
            task_pair = self._active_task(tasks, agent)
            pending_settled = [
                (task_id, task) for task_id, task in tasks.items()
                if task.get("state") in ("completed", "blocked", "exited") and not task.get("acked_at")
                and self._task_matches(task, agent) and self._task_key(task_id, task) not in self._inflight_tasks
            ]
            for task_id, task in pending_settled:
                event = self._task_event(task_id, task, agent, entry, iso, task["state"])
                if event.report:
                    reported_files.add(event.report.path.name)
                events.append(event)
                self._inflight_tasks.add(self._task_key(task_id, task))

            if agent.status != prev.status:
                entry.last_progress_ts = ts
                entry.stalled_reported = False
            if agent.status == "working":
                entry.saw_working = True
                if prev.status != "working" and not new:
                    entry.output_hash = None
                    entry.last_probe_ts = None
                    self._probe_progress(agent, entry, ts, force=True)

            if task_pair:
                task_id, task = task_pair
                if agent.status == "blocked" and (
                    (new and self.emit_initial_blocked) or
                    (not new and (prev.status != "blocked" or agent.state_change_seq != prev.state_change_seq))
                ):
                    marker, report, tail = self._enrich_from_pane(agent, task_id)
                    events.append(WatchEvent(iso, "blocked", agent.label, agent.pane_id,
                                             None if new else prev.status, agent.status,
                                             marker, report, tail, "UI blocked; task not settled"))
                if (agent.status in ("idle", "done") and self._task_key(task_id, task) not in self._inflight_tasks
                    and (entry.saw_working or agent.state_change_seq > task.get("baseline_state_change_seq", 0))):
                    event = self._task_event(task_id, task, agent, entry, iso)
                    if self._settle_task(task_id, task, event.kind):
                        events.append(event)
                        if event.report:
                            reported_files.add(event.report.path.name)
                        entry.saw_working = False
                stall = self._stall_event(agent, entry, ts, iso, task_id)
                if stall:
                    events.append(stall)
            else:
                if new and not pending_settled:
                    if agent.status == "blocked" and self.emit_initial_blocked:
                        marker, report, tail = self._enrich_from_pane(agent)
                        events.append(WatchEvent(iso, "blocked", agent.label, agent.pane_id,
                                                 None, agent.status, marker, report, tail,
                                                 "already blocked at startup" if not self._initialized else "newly discovered blocked worker"))
                    elif agent.status == "done" and self.emit_initial_done:
                        marker, report, tail = self._enrich_from_pane(agent)
                        events.append(WatchEvent(iso, "blocked" if marker and marker.kind == "BLOCKED" else "completed",
                                                 agent.label, agent.pane_id, None, agent.status,
                                                 marker, report, tail, "already done at discovery"))
                else:
                    if agent.status == "blocked" and (prev.status != "blocked" or agent.state_change_seq != prev.state_change_seq):
                        marker, report, tail = self._enrich_from_pane(agent)
                        events.append(WatchEvent(iso, "blocked", agent.label, agent.pane_id,
                                                 prev.status, agent.status, marker, report, tail))
                    elif agent.status in ("idle", "done") and (
                        entry.saw_working or agent.completion_seq is not None
                        and agent.completion_seq != entry.last_completion_seq
                        # unknown->done with a first seq is agent startup, not a finished turn
                        and (prev.status != "unknown" or entry.last_completion_seq is not None)
                    ):
                        marker, report, tail = self._enrich_from_pane(agent)
                        events.append(WatchEvent(iso, "blocked" if marker and marker.kind == "BLOCKED" else "completed",
                                                 agent.label, agent.pane_id, prev.status, agent.status,
                                                 marker, report, tail))
                        entry.saw_working = False
                    stall = self._stall_event(agent, entry, ts, iso)
                    if stall:
                        events.append(stall)

            if agent.completion_seq is not None:
                entry.last_completion_seq = agent.completion_seq
            entry.snapshot = agent

        reported_files.update(event.report.path.name for event in events if event.report)
        tracked_reports = {Path(task.get("report_path", "")).name for task in tasks.values()}
        untracked_working = any(
            agent.status == "working" and not self._active_task(tasks, agent)
            for agent in agents
        )
        if self._initialized and not self.workers and not untracked_working:
            for fname, mtime in sorted(current_reports.items()):
                if fname in tracked_reports or fname in reported_files:
                    continue
                if self._reports_mtime.get(fname) != mtime:
                    summary = summarize_report_file(self.reports_dir / fname)
                    events.append(WatchEvent(iso, "report_updated", Path(fname).stem, "-",
                                             None, "report", report=summary,
                                             note="new/updated untracked report file"))
        self._reports_mtime = current_reports
        self._initialized = True
        return events


DEFAULT_INPUT_QUIET_SEC = 2.0
DEFAULT_DRAFT_IDLE_SEC = 300.0
DEFAULT_INPUT_RECHECK_SEC = 0.15

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_COMPOSER_RULE_RE = re.compile(r"^[╭╰]?[─═]{3,}[╮╯]?$")
_BOX_LEAD_RE = re.compile(r"^[│┃║]\s?")
_MODAL_EDGE_RE = re.compile(r"^[\s│┃║|╭╰╮╯]+|[\s│┃║|╭╰╮╯]+$")
_MODAL_HINT_SEP_RE = re.compile(r"\s*[·•|;]\s*|\s*,\s+|\s+/\s+|\s{2,}")
_STATUS_PATH_RE = re.compile(r"(?:^|[\s·•|(\[])(?:~/|/[A-Za-z0-9._-]+/)|[·•|]\s*/[A-Za-z0-9._-]+")
_STATUS_BRANCH_RE = re.compile(r"\[?\s*⎇\s+")
_STATUS_CHROME_RE = re.compile(
    r"(?:^|\s)←\s*(?:open\s+sidebar|for\s+agents)\b"
    r"|\?\s+for\s+shortcuts\b"
    r"|⏵⏵"
    r"|\b(?:Run\s+on|Session|Title|Branch|Project|Workspace|Repo)\s*:"
    r"|\bAIC\s+used\b"
    r"|\b\d+(?:\.\d+)?[KM]\s+context\b"
    r"|\b\d+%\s+(?:context\s+)?left\b"
    r"|\b\d+(?:\.\d+)?k\s+tokens\b"
    r"|\bshift\+tab\s+to\s+cycle\b",
    re.I,
)
_NAMED_KEY_ATOM = (
    r"(?:"
    r"↑/↓|↓/↑|↑↓|↓↑|←/→|→/←|←→|up/down|left/right"
    r"|[↑↓←→↵⏎?]"
    r"|(?:ctrl|alt|cmd|meta|shift)\+[a-z0-9↑↓←→/+-]+"
    r"|esc(?:ape)?|enter|return|tab|space|backspace|del(?:ete)?|pgup|pgdn|home|end|up|down|left|right"
    r"|[a-z0-9]/[a-z0-9]"
    r"|\d-\d"
    r")"
)
_NAMED_KEY_SPEC = rf"{_NAMED_KEY_ATOM}(?:\s*(?:/|or)\s*{_NAMED_KEY_ATOM})?"
_MODAL_PRIMARY_SEG_RE = re.compile(
    r"^(?:(?:press|use)\s+)?(?:"
    r"(?:(?:ctrl\+c\s+or\s+)?(?:esc|escape)(?:\s+or\s+ctrl\+c)?)(?:\s+again)?(?::?\s+(?:to\s+)?)"
    r"(?:cancel|close|back|go\s+back|skip|exit|dismiss|abort|quit|stop)"
    r"|(?:enter|return|↵|⏎)(?::?\s+(?:to\s+)?)"
    r"(?:select|confirm|submit|continue|accept|proceed|approve|review|open|choose|apply)"
    r"|(?:↑/↓|↓/↑|↑↓|↓↑|up/down|j/k)(?:\s+or\s+(?:↑/↓|↓/↑|↑↓|↓↑|up/down|j/k))?(?::?\s+(?:to\s+)?)"
    r"(?:navigate|move|select|scroll|choose)"
    r"|(?:\[y/n\]|\(y/n\)|y/n)(?:\s+(?:to\s+)?(?:confirm|approve|allow|accept|continue))?"
    r")$",
    re.I,
)
_MODAL_COMPANION_SEG_RE = re.compile(
    rf"^(?:(?:press|use)\s+)?(?:"
    rf"{_NAMED_KEY_SPEC}(?::?\s+(?:to\s+)?)[a-z][a-z0-9_-]*(?:\s+[a-z0-9_-]+){{0,3}}"
    r"|type\s+to\s+(?:filter|search)"
    r")$",
    re.I,
)
_MODAL_SINGLE_KEY_SEG_RE = re.compile(
    r"^[a-z0-9]\s+(?:to\s+)?[a-z][a-z0-9_-]*(?:\s+[a-z0-9_-]+){0,2}$"
)
_MODAL_YN_PROMPT_RE = re.compile(
    r"^(?:(?:.{1,80}\?|(?:confirm|proceed|continue|allow|accept|approve|trust|overwrite))\s+)?"
    r"(?:\[y/n\]|\(y/n\))$",
    re.I,
)
_UNRELIABLE_DRAFT_RE = re.compile(r"\[(?:Pasted\b[^\]]*|Image\s*#\d+[^\]]*)\]", re.I)
# Verified on real copilot (1.0.127), claude, and codex panes:
# ctrl+a/ctrl+k (and ctrl+u/ctrl+k fallback) clear single/multi-line drafts without opening modals,
# submitting, or interrupting. Never send ctrl+e (opens Copilot's "change environment" modal),
# enter, ctrl+c, or esc.
_DEFAULT_CLEAR_LINE_KEYS: tuple[tuple[str, ...], ...] = (("ctrl+a", "ctrl+k"), ("ctrl+u", "ctrl+k"))
_CLI_CLEAR_LINE_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {
    "copilot": (("ctrl+a", "ctrl+k"), ("ctrl+u", "ctrl+k")),
    "claude": (("ctrl+a", "ctrl+k"), ("ctrl+u", "ctrl+k")),
    "codex": (("ctrl+a", "ctrl+k"), ("ctrl+u", "ctrl+k")),
}
_PLAIN_PLACEHOLDER_PATTERNS = (
    # Copilot CLI
    re.compile(r"^Type\s+@\s+to\s+mention\s+files\b.*", re.I),
    re.compile(r"^Ask\s+(?:Copilot|Claude|anything)(?:\.{3}|…)?$", re.I),
    re.compile(r"^(?:Enter|Write|Type)\s+a\s+(?:prompt|message)(?:\.{3}|…)?$", re.I),
    re.compile(r"^Send\s+a\s+message(?:\.{3}|…)?$", re.I),
    # Claude Code CLI
    re.compile(r'^Try\s+"[^"]+(?:"|…|\.{3})$'),
    # Codex CLI built-in rotating placeholders
    re.compile(r"^Ask\s+Codex\s+to\s+do\s+anything$", re.I),
    re.compile(r"^Ask\s+a\s+follow-up\s+question$", re.I),
    re.compile(r"^Explain\s+this\s+codebase$", re.I),
    re.compile(r"^Find\s+and\s+fix\s+a\s+bug\s+in\s+@\S+$", re.I),
    re.compile(r"^Summarize\s+recent\s+commits$", re.I),
    re.compile(r"^Implement\s+\{[^}]+\}$", re.I),
    re.compile(r"^Write\s+tests\s+for\s+@\S+$", re.I),
    re.compile(r"^Improve\s+documentation\s+in\s+@\S+$", re.I),
    re.compile(r"^Run\s+tests\s+and\s+fix\s+any\s+failures$", re.I),
    re.compile(r"^Use\s+/skills\s+to\s+list\s+available\s+skills$", re.I),
    # Inline ghost-suggestion hint suffix (plain-text fallback)
    re.compile(r"^.*\s{2,}(?:tab\s+to\s+accept|→\s*accept|↵\s*send)$", re.I),
)


@dataclasses.dataclass(frozen=True)
class ComposerState:
    found: bool
    has_text: bool
    composer_text: str
    fingerprint: str
    reliable: bool = True
    line_count: int = 0


@dataclasses.dataclass
class StashedDraft:
    path: Path
    text: str
    pane_id: str
    target: str
    kind: str | None = None
    stashed_at: float = 0.0


@dataclasses.dataclass
class InputGuardState:
    last_fp: str | None = None
    last_active_ts: float | None = None
    defer_since: float | None = None
    draft_fp: str | None = None
    draft_unchanged_since: float | None = None
    draft_alerted: bool = False
    next_check_ts: float = 0.0
    backoff_sec: float = 1.0
    stashed_drafts: list[StashedDraft] = dataclasses.field(default_factory=list)
    quiet_sec: float = DEFAULT_INPUT_QUIET_SEC
    draft_idle_sec: float = DEFAULT_DRAFT_IDLE_SEC
    recheck_delay: float = 0.0
    wait: Callable[[float], Any] = time.sleep

    @property
    def stashed_draft(self) -> StashedDraft | None:
        return self.stashed_drafts[-1] if self.stashed_drafts else None

    def reset(self, *, keep_stashed: bool = True) -> None:
        self.last_fp = None
        self.last_active_ts = None
        self.defer_since = None
        self.draft_fp = None
        self.draft_unchanged_since = None
        self.draft_alerted = False
        self.next_check_ts = 0.0
        self.backoff_sec = 1.0
        if not keep_stashed:
            self.stashed_drafts.clear()


def _is_plain_placeholder(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    return any(pat.fullmatch(stripped) for pat in _PLAIN_PLACEHOLDER_PATTERNS)


def _scan_ansi_chars(raw_line: str) -> list[tuple[str, bool, bool, bool]]:
    """Return `(char, dim, muted, reverse)` tuples across a single ANSI terminal line."""
    chars: list[tuple[str, bool, bool, bool]] = []
    dim = False
    muted = False
    reverse = False
    pos = 0
    for match in _ANSI_RE.finditer(raw_line):
        if match.start() > pos:
            for ch in raw_line[pos:match.start()]:
                chars.append((" " if ch == "\xa0" else ch, dim, muted, reverse))
        seq = match.group(0)
        if seq.startswith("\x1b[") and seq.endswith("m"):
            body = seq[2:-1]
            raw_codes = body.split(";") if body else ["0"]
            codes: list[int] = []
            for tok in raw_codes:
                if not tok:
                    codes.append(0)
                elif tok.isdigit():
                    codes.append(int(tok))
            i = 0
            while i < len(codes):
                code = codes[i]
                if code == 0:
                    dim = False
                    muted = False
                    reverse = False
                elif code == 2:
                    dim = True
                elif code == 22:
                    dim = False
                elif code == 7:
                    reverse = True
                elif code == 27:
                    reverse = False
                elif code == 90:
                    muted = True
                elif code == 39 or (30 <= code <= 37) or (91 <= code <= 97):
                    muted = False
                elif code in (38, 48):
                    if i + 2 < len(codes) and codes[i + 1] == 5:
                        if code == 38:
                            n = codes[i + 2]
                            muted = n == 8 or (236 <= n <= 249)
                        i += 3
                        continue
                    if i + 4 < len(codes) and codes[i + 1] == 2:
                        if code == 38:
                            r, g, b = codes[i + 2], codes[i + 3], codes[i + 4]
                            avg = (r + g + b) / 3.0
                            muted = (max(r, g, b) - min(r, g, b) <= 18) and (60.0 <= avg <= 175.0)
                        i += 5
                        continue
                i += 1
        pos = match.end()
    if pos < len(raw_line):
        for ch in raw_line[pos:]:
            chars.append((" " if ch == "\xa0" else ch, dim, muted, reverse))
    return chars


def _strip_styled_box_edges(chars: list[tuple[str, bool, bool, bool]], strip_left_box: bool) -> list[tuple[str, bool, bool, bool]]:
    end = len(chars)
    while end > 0 and chars[end - 1][0].isspace():
        end -= 1
    while end > 0 and chars[end - 1][0] in "│┃║▐█":
        end -= 1
    while end > 0 and chars[end - 1][0].isspace():
        end -= 1
    start = 0
    if strip_left_box:
        while start < end and chars[start][0].isspace():
            start += 1
        if start < end and chars[start][0] in "│┃║":
            start += 1
            if start < end and chars[start][0] == " ":
                start += 1
    return chars[start:end]


def _is_codex_shortcut_footer(line: str) -> bool:
    s = line.lstrip()
    return (
        s.startswith("← for agents")
        or "? for shortcuts" in s
        or bool(re.search(r"\b\d+%\s+(?:context\s+)?left\b", s, re.I))
    )


def _is_codex_footer_line(line: str) -> bool:
    s = line.lstrip()
    return _is_codex_shortcut_footer(s) or bool(re.search(r"·\s*(?:~/|/)", s))


def _is_composer_status_line(line: str) -> bool:
    """True when a line is structurally a composer status/metadata footer (cwd, branch, model/context, shortcuts)."""
    cleaned = _MODAL_EDGE_RE.sub("", line).strip()
    if not cleaned:
        return False
    return bool(
        _STATUS_PATH_RE.search(cleaned)
        or _STATUS_BRANCH_RE.search(cleaned)
        or _STATUS_CHROME_RE.search(cleaned)
    )


def _classify_modal_hint_segment(seg: str) -> str | None:
    if _MODAL_PRIMARY_SEG_RE.fullmatch(seg):
        return "primary"
    if _MODAL_COMPANION_SEG_RE.fullmatch(seg) or _MODAL_SINGLE_KEY_SEG_RE.fullmatch(seg):
        return "companion"
    return None


def _is_modal_hint_line(line: str, *, require_multi: bool = False) -> bool:
    """True only when the entire line is structurally a TUI dialog/modal hint row, never free-text footers."""
    cleaned = _MODAL_EDGE_RE.sub("", line).strip()
    if not cleaned or _is_composer_status_line(cleaned):
        return False
    if not require_multi and _MODAL_YN_PROMPT_RE.fullmatch(cleaned):
        return True
    raw_segments = [seg.strip() for seg in _MODAL_HINT_SEP_RE.split(cleaned) if seg.strip()]
    if not raw_segments:
        return False
    segments: list[str] = []
    primary_count = 0
    for seg in raw_segments:
        kind = _classify_modal_hint_segment(seg)
        if kind is not None:
            segments.append(seg)
            if kind == "primary":
                primary_count += 1
            continue
        or_parts = [p.strip() for p in re.split(r"\s+or\s+", seg, flags=re.I) if p.strip()]
        if len(or_parts) < 2:
            return False
        for part in or_parts:
            pkind = _classify_modal_hint_segment(part)
            if pkind is None:
                return False
            segments.append(part)
            if pkind == "primary":
                primary_count += 1
    if primary_count == 0:
        return False
    if require_multi and len(segments) < 2:
        return False
    return True


def _match_composer_prompt_glyph(stripped: str, kind: str | None) -> str | None:
    if not stripped or _OPTION_LINE_RE.match(stripped):
        return None
    if stripped.startswith("❯"):
        rest = stripped[1:]
        if not rest or rest[0].isspace():
            if not re.match(r"^\s*Thought\s+for\s+", rest, re.I):
                return "❯"
    if stripped.startswith("›"):
        rest = stripped[1:]
        if not rest or rest[0].isspace():
            return "›"
    if kind in (None, "claude") and stripped.startswith(">"):
        rest = stripped[1:]
        if not rest or rest[0].isspace():
            return ">"
    return None


def _evaluate_composer_lines(
    raw_lines: Sequence[str],
    body_indices: Sequence[int],
    prompt_glyph: str,
    *,
    strip_left_box: bool,
    clipped: bool = False,
) -> ComposerState:
    styled_lines: list[list[tuple[str, bool, bool, bool]]] = []
    has_ansi = False
    first_seen = False
    for idx in body_indices:
        raw_line = raw_lines[idx]
        if "\x1b[" in raw_line:
            has_ansi = True
        chars = _strip_styled_box_edges(_scan_ansi_chars(raw_line), strip_left_box)
        if not first_seen:
            if not any(not c[0].isspace() for c in chars):
                continue
            first_seen = True
            pos = 0
            while pos < len(chars) and chars[pos][0].isspace():
                pos += 1
            if pos < len(chars) and chars[pos][0] == prompt_glyph:
                pos += 1
            if pos < len(chars) and chars[pos][0] == " ":
                pos += 1
            chars = chars[pos:]
        styled_lines.append(chars)

    while styled_lines and not any(not c[0].isspace() for c in styled_lines[-1]):
        styled_lines.pop()

    non_ws = [item for line in styled_lines for item in line if not item[0].isspace()]
    if not non_ws:
        return ComposerState(found=True, has_text=False, composer_text="", fingerprint="composer:empty", reliable=True, line_count=0)

    plain_lines = ["".join(c[0] for c in line).rstrip() for line in styled_lines]
    # Remove common 2-space continuation indent used by TUIs on wrapped/multi-line composer rows.
    if len(plain_lines) > 1:
        cleaned_lines = [plain_lines[0]] + [ln[2:] if ln.startswith("  ") else ln for ln in plain_lines[1:]]
    else:
        cleaned_lines = plain_lines
    full_plain = "\n".join(cleaned_lines).strip()

    if has_ansi:
        normal_chars = [item for item in non_ws if not item[1] and not item[2] and not item[3]]
        placeholder_chars = [item for item in non_ws if item[1] or item[2]]
        cursor_chars = [item for item in non_ws if item[3] and not item[1] and not item[2]]
        if not normal_chars:
            if placeholder_chars and (
                not cursor_chars
                or (len(cursor_chars) == 1 and non_ws[0][3] and not non_ws[0][1] and not non_ws[0][2])
            ):
                return ComposerState(
                    found=True,
                    has_text=False,
                    composer_text="",
                    fingerprint="composer:empty",
                    reliable=True,
                    line_count=0,
                )
        else:
            # Extract only non-dim/non-muted text so ghost autocomplete after a real draft never masks the draft.
            normal_lines: list[str] = []
            for line in styled_lines:
                kept = "".join(c[0] for c in line if not c[1] and not c[2]).rstrip()
                if kept.strip():
                    normal_lines.append(kept)
            if len(normal_lines) > 1:
                normal_cleaned = [normal_lines[0]] + [ln[2:] if ln.startswith("  ") else ln for ln in normal_lines[1:]]
            else:
                normal_cleaned = normal_lines
            normal_plain = "\n".join(normal_cleaned).strip()
            if len(normal_cleaned) == 1 and _is_plain_placeholder(normal_plain):
                return ComposerState(
                    found=True,
                    has_text=False,
                    composer_text="",
                    fingerprint="composer:empty",
                    reliable=True,
                    line_count=0,
                )
            full_plain = normal_plain or full_plain
            cleaned_lines = normal_cleaned or cleaned_lines
    else:
        if len(cleaned_lines) == 1 and _is_plain_placeholder(full_plain):
            return ComposerState(
                found=True,
                has_text=False,
                composer_text="",
                fingerprint="composer:empty",
                reliable=True,
                line_count=0,
            )

    reliable = (
        not clipped
        and bool(full_plain)
        and len(cleaned_lines) <= 10
        and not _UNRELIABLE_DRAFT_RE.search(full_plain)
    )
    fp = "composer:" + hashlib.sha1(full_plain.encode("utf-8")).hexdigest()
    return ComposerState(
        found=True,
        has_text=True,
        composer_text=full_plain,
        fingerprint=fp,
        reliable=reliable,
        line_count=len(cleaned_lines),
    )


def extract_composer_state(text: str, kind: str | None = None) -> ComposerState:
    """Inspect visible pane output (plain or ANSI) to detect user input across Copilot, Claude, and Codex."""
    raw_lines = text.splitlines()
    plain_lines = [_BOX_END_RE.sub("", _ANSI_RE.sub("", line).replace("\xa0", " ")).rstrip() for line in raw_lines]
    non_empty = [i for i, line in enumerate(plain_lines) if line.strip()]
    if not non_empty:
        return ComposerState(found=False, has_text=False, composer_text="", fingerprint="bottom:", reliable=False)

    tail = non_empty[-24:]

    # Layout A: paired horizontal rules or bordered box (Copilot CLI, Claude Code CLI).
    # Only reject when a genuine dialog/modal hint row appears below `bot` or inside a
    # bordered box without a composer footer — never scan transcript lines above `top`
    # or free-text status/cwd/branch/title footer lines.
    for bot in reversed(tail[-14:]):
        if not _COMPOSER_RULE_RE.fullmatch(plain_lines[bot].strip()):
            continue
        top: int | None = None
        for cand in range(bot - 1, max(-1, bot - 19), -1):
            if _COMPOSER_RULE_RE.fullmatch(plain_lines[cand].strip()):
                top = cand
                break
        if top is None:
            continue
        footer_lines = [plain_lines[k] for k in range(bot + 1, len(plain_lines)) if plain_lines[k].strip()]
        has_composer_footer = any(_is_composer_status_line(line) for line in footer_lines)
        if any(_is_modal_hint_line(line, require_multi=has_composer_footer) for line in footer_lines):
            continue
        body_indices = list(range(top + 1, bot))
        first_plain = ""
        first_pos: int | None = None
        strip_left_box = plain_lines[top].strip().startswith("╭") or plain_lines[bot].strip().startswith("╰")
        for pos, idx in enumerate(body_indices):
            cand_line = plain_lines[idx].strip()
            if strip_left_box or cand_line.startswith(("│", "┃", "║")):
                cand_line = _BOX_LEAD_RE.sub("", cand_line).strip()
                strip_left_box = True
            if cand_line:
                first_plain = cand_line
                first_pos = pos
                break
        if strip_left_box and first_pos is not None and not has_composer_footer and any(
            _is_modal_hint_line(plain_lines[idx]) for idx in body_indices[first_pos + 1:]
        ):
            continue
        glyph = _match_composer_prompt_glyph(first_plain, kind)
        if glyph in ("❯", ">"):
            return _evaluate_composer_lines(
                raw_lines,
                body_indices,
                glyph,
                strip_left_box=strip_left_box,
            )

    # Layout B: Codex CLI unruled `›` prompt above model/shortcut footer.
    # Never run modal/blocker hint detection on Codex's free-text model/cwd/thread-title
    # footer; only reject if a genuine modal hint row appears below the footer.
    for i in reversed(tail[-16:]):
        stripped = plain_lines[i].lstrip()
        if _match_composer_prompt_glyph(stripped, kind) != "›":
            continue
        footer_idx: int | None = None
        last_shortcut_footer_idx: int | None = None
        for k in range(i + 1, len(plain_lines)):
            if _is_codex_footer_line(plain_lines[k]):
                if footer_idx is None:
                    footer_idx = k
                if _is_codex_shortcut_footer(plain_lines[k]):
                    last_shortcut_footer_idx = k
        if footer_idx is None:
            continue
        has_shortcut_footer = last_shortcut_footer_idx is not None
        scan_start = (last_shortcut_footer_idx + 1) if has_shortcut_footer else (footer_idx + 1)
        footer_is_status = has_shortcut_footer or _is_composer_status_line(plain_lines[footer_idx])
        if any(
            _is_modal_hint_line(plain_lines[k], require_multi=footer_is_status)
            for k in range(scan_start, len(plain_lines))
        ):
            continue
        body_indices = list(range(i, footer_idx))
        return _evaluate_composer_lines(raw_lines, body_indices, "›", strip_left_box=False)

    # Layout C: fallback bare bottom prompt glyph (`❯` or `›`) without visible top rule.
    # Only reject when a genuine modal hint row appears strictly below `cand_idx`.
    last_idx = tail[-1]
    cand_idx = last_idx
    if len(tail) >= 2 and (
        "? for shortcuts" in plain_lines[last_idx]
        or plain_lines[last_idx].lstrip().startswith(("← open sidebar", "← for agents"))
    ):
        cand_idx = tail[-2]
    if not any(_is_modal_hint_line(plain_lines[k]) for k in range(cand_idx + 1, len(plain_lines))):
        glyph = _match_composer_prompt_glyph(plain_lines[cand_idx].lstrip(), kind)
        if glyph in ("❯", "›"):
            return _evaluate_composer_lines(raw_lines, [cand_idx], glyph, strip_left_box=False, clipped=True)

    bottom_text = "\n".join(plain_lines[i] for i in tail[-4:])
    return ComposerState(
        found=False,
        has_text=False,
        composer_text="",
        fingerprint="bottom:" + output_fingerprint(bottom_text),
        reliable=False,
    )


def _read_visible_for_input_check(client: HerdrClient, target: str) -> str | None:
    try:
        return client.read_agent(target, source="visible", fmt="ansi")
    except HerdrError:
        try:
            return client.read_agent(target, source="visible")
        except HerdrError:
            return None


def _save_draft_file(orch_dir: Path, text: str) -> Path:
    drafts_dir = orch_dir / "drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S-%f")[:-3]
    dest = drafts_dir / f"{stamp}.txt"
    suffix = 2
    while dest.exists():
        dest = drafts_dir / f"{stamp}-{suffix}.txt"
        suffix += 1
    fd, tmp = tempfile.mkstemp(prefix=".draft-", suffix=".txt", dir=drafts_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return dest


def _clear_composer_input(
    client: HerdrClient,
    target: str,
    kind: str | None,
    line_count: int,
    *,
    recheck_delay: float = 0.0,
    wait: Callable[[float], Any] = time.sleep,
) -> tuple[bool, str]:
    """Clear the pane's input box safely per CLI kind and verify a recognized empty composer."""
    def probe_after_clear() -> tuple[str, str]:
        try:
            live = client.get_agent(target)
        except HerdrError as exc:
            return "abort", f"could not re-check agent state after clear keys: {exc}"
        if live.status not in ("idle", "done"):
            return "abort", f"pane became {live.status} after clear keys (possible modal); aborting without extra keys"
        raw = _read_visible_for_input_check(client, target)
        if raw is None:
            return "abort", "could not read visible pane after clear keys; aborting without extra keys"
        state = extract_composer_state(raw, kind=kind)
        if not state.found:
            return "abort", "composer not recognized after clear keys (possible modal/overlay); aborting without extra keys"
        if not state.has_text:
            return "empty", ""
        return "non_empty", ""

    key_sequences = _CLI_CLEAR_LINE_KEYS.get((kind or "").lower(), _DEFAULT_CLEAR_LINE_KEYS)
    primary_keys = key_sequences[0]
    try:
        if line_count <= 1:
            for seq in key_sequences:
                client.send_keys(target, *seq)
                if recheck_delay > 0:
                    wait(recheck_delay)
                outcome, detail = probe_after_clear()
                if outcome == "empty":
                    return True, ""
                if outcome == "abort":
                    return False, detail
            return False, "composer still non-empty after clear key sequences"

        rounds = min(max(line_count, 2) + 2, 10)
        client.send_keys(target, *(["down"] * min(line_count, 8)))
        for idx in range(rounds):
            keys = primary_keys if idx == 0 else ("backspace", *primary_keys)
            client.send_keys(target, *keys)
            if recheck_delay > 0:
                wait(recheck_delay)
            outcome, detail = probe_after_clear()
            if outcome == "empty":
                return True, ""
            if outcome == "abort":
                return False, detail
        return False, "multi-line composer still non-empty after bounded clear attempts"
    except HerdrError as exc:
        return False, f"clear keys failed: {exc}"


def _restore_draft_text(client: HerdrClient, pane_id: str, text: str) -> None:
    """Type saved draft text back into the pane without pressing Enter."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in normalized:
        client.send_text_to_pane(pane_id, normalized)
        return
    lines = normalized.split("\n")
    for idx, line in enumerate(lines):
        if line:
            client.send_text_to_pane(pane_id, line)
        if idx + 1 < len(lines):
            client.send_keys(pane_id, "ctrl+j")


def _alert_pending_draft(
    client: HerdrClient,
    target: str,
    pending_summary: str,
    stable_sec: float,
    reason: str = "",
) -> None:
    """Emit a best-effort non-input Herdr notification when an unchanged draft blocks delivery."""
    mins = max(1, int(round(stable_sec / 60.0)))
    title = f"orch-watch: {pending_summary}"
    body = f"Manager ({target}) has an unsent draft unchanged for ~{mins}m"
    if reason:
        body += f" ({reason})"
    body += "; clear or send it to deliver queued updates."
    try:
        client.show_notification(title, body=body, sound="request")
    except HerdrError:
        pass


def check_pane_input_ready(
    client: HerdrClient,
    mgr: AgentSnapshot,
    target: str,
    guard: InputGuardState,
    *,
    orch_dir: Path | None = None,
    allow_stash: bool = True,
    now: float | None = None,
    quiet_sec: float = DEFAULT_INPUT_QUIET_SEC,
    draft_idle_sec: float = DEFAULT_DRAFT_IDLE_SEC,
    recheck_delay: float = 0.0,
    wait: Callable[[float], Any] = time.sleep,
    context_label: str = "delivery",
    pending_summary: str = "pending orch events",
) -> tuple[bool, str, Path | None]:
    """Return `(True, "", stashed_path)` only when the input box is empty and stable.

    - Changing or recently active input: defers without touching user text.
    - Non-empty draft unchanged for `draft_idle_sec`: stashes exact text to `.orch/drafts/<ts>.txt`,
      clears composer safely, re-checks empty, and records `guard.stashed_draft` for later restore.
    - Unreliable read/clear or stash disabled: keeps waiting and raises a non-input Herdr notification once.
    - Always performs a second visible read right before returning True to minimize the race window.
    """
    ts = time.monotonic() if now is None else now
    kind = mgr.kind
    if guard.defer_since is not None and ts < guard.next_check_ts:
        return False, "", None

    def defer(reason_kind: str, *, remaining_quiet: float | None = None, alerted: bool = False) -> tuple[bool, str, None]:
        if guard.defer_since is None:
            guard.defer_since = ts
            guard.backoff_sec = 1.0
        max_backoff = 10.0 if alerted else 5.0
        delay = guard.backoff_sec
        if remaining_quiet is not None:
            delay = max(0.2, min(delay, remaining_quiet))
        guard.next_check_ts = ts + delay
        if remaining_quiet is None:
            guard.backoff_sec = min(max_backoff, guard.backoff_sec * 2)
        return False, f"{context_label} deferred: {reason_kind}", None

    def fallback_wait_and_alert(stable_sec: float, detail: str) -> tuple[bool, str, None]:
        if guard.defer_since is None:
            guard.defer_since = ts
        guard.next_check_ts = ts + 10.0
        guard.backoff_sec = 10.0
        if not guard.draft_alerted:
            guard.draft_alerted = True
            _alert_pending_draft(client, target, pending_summary, stable_sec, detail)
            return (
                False,
                f"{context_label} still deferred after {int(stable_sec)}s unchanged draft ({detail}); "
                f"raised non-input alert and continuing to wait without overwriting user input",
                None,
            )
        return False, "", None

    raw1 = _read_visible_for_input_check(client, target)
    if raw1 is None:
        return defer("could not read visible pane to verify empty input")
    state1 = extract_composer_state(raw1, kind=kind)

    # Non-empty screen with unrecognized composer (e.g. modal/overlay/unsupported TUI):
    # never treat unrecognized as empty for delivery decisions.
    if raw1.strip() and not state1.found:
        guard.last_fp = state1.fingerprint
        guard.last_active_ts = ts
        if state1.fingerprint != guard.draft_fp:
            guard.draft_fp = state1.fingerprint
            guard.draft_unchanged_since = ts
            guard.draft_alerted = False
            return defer("composer not recognized (possible modal/overlay)")
        assert guard.draft_unchanged_since is not None
        stable_sec = ts - guard.draft_unchanged_since
        alert_after = draft_idle_sec if draft_idle_sec > 0 else DEFAULT_DRAFT_IDLE_SEC * 2
        if stable_sec >= alert_after:
            return fallback_wait_and_alert(stable_sec, "composer not recognized (possible modal/overlay)")
        return defer("composer not recognized (possible modal/overlay)")

    if state1.has_text:
        guard.last_fp = state1.fingerprint
        guard.last_active_ts = ts
        if state1.fingerprint != guard.draft_fp:
            guard.draft_fp = state1.fingerprint
            guard.draft_unchanged_since = ts
            guard.draft_alerted = False
            return defer("user is typing in composer")
        assert guard.draft_unchanged_since is not None
        stable_sec = ts - guard.draft_unchanged_since
        if draft_idle_sec <= 0:
            if stable_sec >= DEFAULT_DRAFT_IDLE_SEC * 2:
                return fallback_wait_and_alert(stable_sec, "auto-stash disabled")
            return defer("user has unsent input in composer")
        if stable_sec < draft_idle_sec:
            return defer("user has unsent input in composer", remaining_quiet=draft_idle_sec - stable_sec)
        if guard.draft_alerted:
            return fallback_wait_and_alert(stable_sec, "draft unchanged; waiting for user to clear or send")

        # Abandoned draft threshold reached: verify once more the user didn't just resume typing.
        if recheck_delay > 0:
            wait(recheck_delay)
        raw2 = _read_visible_for_input_check(client, target)
        if raw2 is None:
            return defer("could not re-read visible pane before stashing draft")
        state2 = extract_composer_state(raw2, kind=kind)
        if not state2.found:
            guard.last_fp = state2.fingerprint
            guard.last_active_ts = ts
            return defer("composer no longer recognized before stash")
        if not state2.has_text:
            guard.draft_fp = None
            guard.draft_unchanged_since = None
            guard.draft_alerted = False
            guard.last_fp = state2.fingerprint
            guard.last_active_ts = ts
            return defer("pane input just cleared; waiting for quiet period", remaining_quiet=quiet_sec)
        if state2.fingerprint != state1.fingerprint:
            guard.draft_fp = state2.fingerprint
            guard.draft_unchanged_since = ts
            guard.draft_alerted = False
            guard.last_fp = state2.fingerprint
            guard.last_active_ts = ts
            return defer("user resumed typing before stash")

        if not allow_stash or orch_dir is None or not state2.reliable or not state2.composer_text:
            reason = "draft cannot be read reliably" if not state2.reliable else "auto-stash unavailable"
            return fallback_wait_and_alert(stable_sec, reason)

        # Ensure the Manager did not start a turn while we were checking.
        try:
            live_mgr = client.get_agent(target)
        except HerdrError as exc:
            return defer(f"could not re-verify manager idle before stash: {exc}")
        if live_mgr.status not in ("idle", "done"):
            guard.reset(keep_stashed=True)
            return False, f"manager became {live_mgr.status}; draft stash skipped", None

        try:
            draft_path = _save_draft_file(orch_dir, state2.composer_text)
        except OSError as exc:
            return fallback_wait_and_alert(stable_sec, f"could not save draft file: {exc}")

        cleared, clear_err = _clear_composer_input(
            client,
            target,
            kind,
            state2.line_count,
            recheck_delay=recheck_delay,
            wait=wait,
        )
        if not cleared:
            return fallback_wait_and_alert(stable_sec, f"{clear_err}; draft saved at {draft_path}")

        guard.stashed_drafts.append(
            StashedDraft(
                path=draft_path,
                text=state2.composer_text,
                pane_id=live_mgr.pane_id or mgr.pane_id,
                target=target,
                kind=kind,
                stashed_at=ts,
            )
        )
        guard.reset(keep_stashed=True)
        guard.last_fp = "composer:empty"
        return True, "", draft_path

    # Composer is currently empty (or placeholder-only).
    guard.draft_fp = None
    guard.draft_unchanged_since = None
    guard.draft_alerted = False

    if guard.last_fp is not None and state1.fingerprint != guard.last_fp:
        guard.last_fp = state1.fingerprint
        guard.last_active_ts = ts
        return defer("pane input recently changed; waiting for quiet period", remaining_quiet=quiet_sec)

    guard.last_fp = state1.fingerprint
    if guard.last_active_ts is not None:
        elapsed_quiet = ts - guard.last_active_ts
        if elapsed_quiet < quiet_sec:
            return defer("pane input recently active; waiting for quiet period", remaining_quiet=quiet_sec - elapsed_quiet)

    # Pre-send re-check right before injection to minimize the race window with live typing.
    if recheck_delay > 0:
        wait(recheck_delay)
    raw2 = _read_visible_for_input_check(client, target)
    if raw2 is None:
        return defer("could not re-read visible pane before sending")
    state2 = extract_composer_state(raw2, kind=kind)
    if (raw2.strip() or state1.found) and not state2.found:
        guard.last_fp = state2.fingerprint
        guard.last_active_ts = ts
        return defer("composer not recognized during pre-send check")
    if state2.has_text:
        guard.last_fp = state2.fingerprint
        guard.last_active_ts = ts
        guard.draft_fp = state2.fingerprint
        guard.draft_unchanged_since = ts
        guard.draft_alerted = False
        return defer("user started typing before send")
    if state2.fingerprint != state1.fingerprint:
        guard.last_fp = state2.fingerprint
        guard.last_active_ts = ts
        return defer("pane input changed during pre-send check; waiting for quiet period", remaining_quiet=quiet_sec)

    guard.defer_since = None
    guard.next_check_ts = 0.0
    guard.backoff_sec = 1.0
    return True, "", None


def try_restore_stashed_draft(
    client: HerdrClient,
    guard: InputGuardState,
    *,
    recheck_delay: float = 0.0,
    wait: Callable[[float], Any] = time.sleep,
) -> tuple[bool, str]:
    """Restore stashed abandoned draft(s) in order when the Manager is idle with a recognized empty composer."""
    drafts = list(guard.stashed_drafts)
    if not drafts:
        return False, ""
    latest = drafts[-1]
    try:
        mgr = client.get_agent(latest.pane_id or latest.target)
    except HerdrError:
        return False, ""
    if mgr.status not in ("idle", "done"):
        return False, ""
    kind = mgr.kind or latest.kind
    target = mgr.pane_id or latest.target
    raw1 = _read_visible_for_input_check(client, target)
    if raw1 is None:
        return False, ""
    state1 = extract_composer_state(raw1, kind=kind)
    if not state1.found or state1.has_text:
        return False, ""
    if recheck_delay > 0:
        wait(recheck_delay)
    raw2 = _read_visible_for_input_check(client, target)
    if raw2 is None:
        return False, ""
    state2 = extract_composer_state(raw2, kind=kind)
    if not state2.found or state2.has_text or state2.fingerprint != state1.fingerprint:
        return False, ""
    combined_text = "\n".join(item.text for item in drafts)
    paths_str = ", ".join(item.path.as_posix() for item in drafts)
    pane_id = mgr.pane_id or latest.pane_id
    try:
        _restore_draft_text(client, pane_id, combined_text)
    except HerdrError as exc:
        # Never lose the draft: keep all files on disk and clear in-memory retry loop after logging.
        guard.stashed_drafts.clear()
        return False, f"failed to restore stashed draft ({exc}); draft preserved at {paths_str}"
    guard.stashed_drafts.clear()
    guard.reset(keep_stashed=False)
    return True, f"restored stashed draft from {paths_str} (without pressing Enter)"


@dataclasses.dataclass
class NotifyGate:
    delivery_ts: float | None = None
    state_change_seq: int | None = None
    error_seq: int | None = None
    error_ts: float | None = None
    next_retry_ts: float = 0.0
    backoff_sec: float = 1.0
    submitted_events: list[WatchEvent] = dataclasses.field(default_factory=list)
    uncertain_events: list[WatchEvent] = dataclasses.field(default_factory=list)
    confirmed_events: list[WatchEvent] = dataclasses.field(default_factory=list)
    stuck_warned: bool = False
    hint: str = ""
    # Herdr can misreport an idle Manager as working (e.g. a detection phrase left in its scrollback).
    stale_fp: str | None = None
    stale_since: float = 0.0
    forced: bool = False
    delivery_fp: str | None = None
    input_guard: InputGuardState = dataclasses.field(default_factory=InputGuardState)


def _visible_fingerprint(client: HerdrClient, target: str) -> tuple[str | None, list[str]]:
    try:
        text = client.read_agent(target, source="visible")
    except HerdrError:
        return None, []
    return output_fingerprint(text), [line for line in text.splitlines() if line.strip()]


def _manager_looks_idle(client: HerdrClient, target: str, gate: NotifyGate, ts: float, after_sec: float) -> bool:
    """True when Herdr says `working` but the footer shows no working indicator and the screen is static."""
    fp, lines = _visible_fingerprint(client, target)
    if fp is None or any(_WORKING_FOOTER_RE.search(line) for line in lines[-6:]):
        gate.stale_fp = None
        return False
    if fp != gate.stale_fp:
        gate.stale_fp, gate.stale_since = fp, ts
        return False
    return ts - gate.stale_since >= after_sec


def try_notify_manager(
    client: HerdrClient,
    manager_target: str,
    pending_events: list[WatchEvent],
    state_path: Path,
    gate: NotifyGate | None = None,
    now: float | None = None,
    idle_override_sec: float = 20.0,
    *,
    quiet_sec: float | None = None,
    draft_idle_sec: float | None = None,
    recheck_delay: float | None = None,
    wait: Callable[[float], Any] | None = None,
) -> tuple[bool, str]:
    """Submit once, then confirm Manager activity before reporting delivery."""
    if not pending_events:
        return False, "empty"
    gate = gate or NotifyGate()
    ts = time.monotonic() if now is None else now
    if gate.delivery_ts is None and gate.error_seq is None:
        if ts < gate.next_retry_ts:
            return False, "notification backoff"
        if gate.input_guard.defer_since is not None and ts < gate.input_guard.next_check_ts:
            return False, ""
    try:
        mgr = client.get_agent(manager_target)
    except HerdrError as exc:
        if ts >= gate.next_retry_ts:
            gate.next_retry_ts = ts + gate.backoff_sec
            gate.backoff_sec = min(60.0, gate.backoff_sec * 2)
        return False, f"manager lookup failed: {exc}"

    if gate.delivery_ts is not None:
        changed = False
        if mgr.state_change_seq == gate.state_change_seq and gate.forced:
            changed = _visible_fingerprint(client, manager_target)[0] not in (None, gate.delivery_fp)
        if mgr.state_change_seq == gate.state_change_seq and not changed:
            if ts - gate.delivery_ts >= 15 and not gate.stuck_warned:
                gate.stuck_warned = True
                return False, "manager did not start after notification; pending events retained"
            if gate.stuck_warned:
                return False, ""
            return False, "waiting for manager state change after notification"
        gate.confirmed_events = list(gate.submitted_events)
        submitted_ids = {id(event) for event in gate.submitted_events}
        pending_events[:] = [event for event in pending_events if id(event) not in submitted_ids]
        gate.submitted_events.clear()
        gate.delivery_ts = None
        gate.state_change_seq = None
        gate.stuck_warned = False
        gate.backoff_sec = 1.0
        gate.forced = False
        gate.delivery_fp = None
        return True, "confirmed manager activity"

    if gate.error_seq is not None and mgr.state_change_seq != gate.error_seq:
        gate.confirmed_events = list(gate.uncertain_events)
        uncertain_ids = {id(event) for event in gate.uncertain_events}
        pending_events[:] = [event for event in pending_events if id(event) not in uncertain_ids]
        gate.uncertain_events.clear()
        gate.error_seq = None
        gate.error_ts = None
        gate.backoff_sec = 1.0
        return True, "confirmed manager activity after uncertain prompt outcome"
    if ts < gate.next_retry_ts:
        return False, "notification backoff"
    if gate.error_seq is not None:
        if gate.error_ts is not None and ts - gate.error_ts < 15:
            return False, "previous timeout outcome uncertain; waiting before retry"
        gate.error_seq = None
        gate.error_ts = None
        gate.uncertain_events.clear()
    forced = False
    if mgr.status == "working" and idle_override_sec > 0 and _manager_looks_idle(
            client, manager_target, gate, ts, idle_override_sec):
        forced = True
    elif mgr.status not in ("idle", "done"):
        gate.input_guard.reset(keep_stashed=True)
        return False, f"manager is {mgr.status}; queued {len(pending_events)} event(s)"
    else:
        gate.stale_fp = None

    base_digest = format_event_digest(pending_events, state_path, gate.hint)
    ready, defer_reason, stashed_path = check_pane_input_ready(
        client,
        mgr,
        manager_target,
        gate.input_guard,
        orch_dir=state_path.parent,
        allow_stash=not forced,
        now=ts,
        quiet_sec=gate.input_guard.quiet_sec if quiet_sec is None else quiet_sec,
        draft_idle_sec=gate.input_guard.draft_idle_sec if draft_idle_sec is None else draft_idle_sec,
        recheck_delay=gate.input_guard.recheck_delay if recheck_delay is None else recheck_delay,
        wait=gate.input_guard.wait if wait is None else wait,
        context_label="wakeup",
        pending_summary=f"{len(pending_events)} pending orch event(s)",
    )
    if not ready:
        return False, defer_reason

    if stashed_path is not None:
        stash_note = f"Note: idle user draft stashed at {stashed_path.as_posix()} and will be restored when you return to idle."
        combined_hint = f"{gate.hint}\n{stash_note}" if gate.hint else stash_note
        digest = format_event_digest(pending_events, state_path, combined_hint)
    else:
        digest = base_digest

    try:
        client.prompt_agent(manager_target, digest, verify=False)
    except HerdrError as exc:
        if exc.code == "timeout":
            gate.error_seq = mgr.state_change_seq
            gate.error_ts = ts
            gate.uncertain_events = list(pending_events)
        else:
            gate.error_seq = None
            gate.error_ts = None
            gate.uncertain_events.clear()
        gate.next_retry_ts = ts + gate.backoff_sec
        gate.backoff_sec = min(60.0, gate.backoff_sec * 2)
        return False, f"prompt failed ({exc.code or 'error'}): {exc}"

    gate.delivery_ts = ts
    gate.state_change_seq = mgr.state_change_seq
    gate.error_seq = None
    gate.error_ts = None
    gate.submitted_events = list(pending_events)
    gate.forced = forced
    gate.delivery_fp = gate.stale_fp if forced else None
    gate.stale_fp = None
    gate.input_guard.reset(keep_stashed=True)
    if forced:
        return False, "manager reported working but looks idle (stale Herdr detection); submitted anyway"
    if stashed_path is not None:
        return False, f"stashed idle draft at {stashed_path.as_posix()} and submitted; awaiting manager activity"
    return False, "submitted; awaiting manager activity"


def append_event_log(log_path: Path | None, events: Sequence[WatchEvent]) -> None:
    if log_path is None or not events:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            for ev in events:
                fh.write(json.dumps(ev.to_dict(), ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[orch-watch] warning: failed to write event log {log_path}: {exc}", file=sys.stderr)


# ── CLI subcommands ────────────────────────────────────────────


def resolve_orch_dir(args: argparse.Namespace) -> Path:
    if args.machine:
        path = Path(args.orch_dir)
        if not path.is_absolute():
            raise HerdrError("--machine requires an absolute --orch-dir", code="invalid_orch_dir", returncode=2)
        return path
    return Path(args.orch_dir).expanduser().resolve()


def scope_from_args(args: argparse.Namespace, workers: Sequence[str] | None = None) -> str | None:
    if getattr(args, "all_workspaces", False):
        return None
    if args.workspace:
        return args.workspace
    if args.session or args.machine or workers:
        return None
    return os.environ.get("HERDR_WORKSPACE_ID")


def coalesce_events(existing: list[WatchEvent], incoming: Sequence[WatchEvent]) -> None:
    for event in incoming:
        existing[:] = [old for old in existing
                       if (old.kind, old.target, old.task_id) != (event.kind, event.target, event.task_id)]
        existing.append(event)


def ready_target(client: HerdrClient, target: str, force: bool = False) -> AgentSnapshot:
    agent = client.get_agent(target)
    if not force and agent.status not in ("idle", "done"):
        raise HerdrError(f"{target} is {agent.status}; inspect the pane before prompting or use --force",
                         code="target_busy", returncode=3)
    return agent


def cmd_init(args: argparse.Namespace) -> int:
    orch_dir = resolve_orch_dir(args)
    reports_dir = orch_dir / "reports"
    state_path = orch_dir / "STATE.md"

    if args.machine:
        if not reports_dir.is_dir():
            print(f"Error: --machine init requires an existing local {reports_dir}; no directory was created", file=sys.stderr)
            return 2
    else:
        reports_dir.mkdir(parents=True, exist_ok=True)
    gitkeep = reports_dir / ".gitkeep"
    if not gitkeep.exists():
        gitkeep.touch()

    if state_path.exists() and not args.force:
        print(f"Already exists: {state_path} (use --force to overwrite)")
        return 0

    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    content = render_reference("state-template.md", DEFAULT_STATE_TEMPLATE, {
        "<GOAL>": args.goal or "<one-line objective>",
        "<UPDATED>": now_str,
        "<CLI>": resolve_cli_command(),
    })
    state_path.write_text(content, encoding="utf-8")
    print(f"Initialized {state_path} and {reports_dir}/")
    return 0


def cmd_status(args: argparse.Namespace, client: HerdrClient) -> int:
    orch_dir = resolve_orch_dir(args)
    reports_dir = orch_dir / "reports"
    workers = [w.strip() for w in args.workers.split(",") if w.strip()] if args.workers else None
    workspace = scope_from_args(args, workers)
    excludes = [args.manager] if args.manager else []
    if not workers and not args.include_self and not (args.session or args.machine) and os.environ.get("HERDR_PANE_ID"):
        excludes.append(os.environ["HERDR_PANE_ID"])

    watcher = OrchWatcher(
        client=client,
        orch_dir=orch_dir,
        workers=workers,
        workspace=workspace,
        exclude_targets=excludes,
        tail_lines=args.tail_lines,
    )
    agents = watcher.select_workers(client.list_agents())

    rows: list[dict[str, Any]] = []
    for a in agents:
        marker: MarkerInfo | None = None
        report: ReportSummary | None = None
        if args.with_markers or a.status in ("done", "idle", "blocked"):
            try:
                text = client.read_agent(a.pane_id, lines=args.tail_lines)
                marker = parse_terminal_marker(text, a.status)
                if marker:
                    report = inspect_report(reports_dir, marker.task_id)
            except HerdrError:
                pass
        rows.append(
            {
                "name": a.label,
                "pane_id": a.pane_id,
                "kind": a.kind or "-",
                "status": a.status,
                "completion_seq": a.completion_seq,
                "marker": f"{marker.kind} {marker.task_id}" if marker else "-",
                "report": f"{report.path.name} ({report.lines}L)" if report else "-",
            }
        )

    if args.json:
        print(json.dumps({"agents": rows, "reports": sorted(scan_reports(reports_dir).keys())}, ensure_ascii=False, indent=2))
        return 0

    if not rows:
        print("No matching live Herdr agents.")
    else:
        print(f"{'NAME':16s} {'PANE':8s} {'KIND':10s} {'STATUS':8s} {'MARKER':16s} {'REPORT'}")
        for r in rows:
            print(f"{r['name'][:16]:16s} {r['pane_id'][:8]:8s} {r['kind'][:10]:10s} "
                  f"{r['status'][:8]:8s} {r['marker']:16s} {r['report']}")
    rep_files = sorted(scan_reports(reports_dir).keys())
    print(f"Reports ({len(rep_files)}): {', '.join(rep_files) if rep_files else 'none'}")
    return 0


REVIEW_CLOSED = {"ACCEPTED", "ACCEPTED_WITH_RISKS", "ESCALATED"}
REVIEW_PENDING = {"blocking": "REVIEWING", "fix": "FIXING"}
REVIEW_READY = {"READY": "blocking", "DELTA_READY": "blocking", "FIX_READY": "fix"}
REVIEW_CAPS = range(2, 6)
REVIEW_FILE = "review_gates.json"


def require_review(valid: Any, message: str) -> None:
    if not valid:
        raise HerdrError(message, code="review_gate", returncode=2)


def review_sha(value: str) -> str:
    require_review(re.fullmatch(r"[0-9a-fA-F]{7,64}", value), "expected a pinned commit SHA")
    return value.lower()


def review_ids(value: str) -> list[str]:
    ids = value.split(",") if value else []
    require_review(all(TASK_ID_RE.fullmatch(item) for item in ids), "invalid comma-separated IDs")
    return sorted(set(ids))


def load_reviews(orch_dir: Path) -> dict[str, Any]:
    path = orch_dir / REVIEW_FILE
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
        gates, reviewers = registry["gates"], registry["reviewers"]
        valid = isinstance(reviewers, list) and all(isinstance(pane, str) and pane for pane in reviewers)
        for gate in gates.values():
            valid &= (gate["reviewer"] in reviewers and (not gate["advisory"] or gate["advisory"] in reviewers)
                      and gate["phase"] in (REVIEW_CLOSED | set(REVIEW_PENDING.values()) | REVIEW_READY.keys())
                      and type(gate["cap"]) is int and gate["cap"] in REVIEW_CAPS
                      and type(gate["round"]) is int and 0 <= gate["round"] <= gate["cap"]
                      and all(isinstance(gate[key], list) and all(TASK_ID_RE.fullmatch(item) for item in gate[key])
                              for key in ("members", "open_ids", "critical_ids", "critical_history", "frozen_ids"))
                      and all(isinstance(gate[key], str) for key in ("initial", "candidate", "reviewed", "selected", "last_review")))
            for task, attempt in gate["assignments"].items():
                valid &= bool(TASK_ID_RE.fullmatch(task) and isinstance(attempt["pane"], str)
                              and attempt["role"] in ("blocking", "advisory", "fix") and isinstance(attempt["sha"], str)
                              and type(attempt["round"]) is int and type(attempt["reserved_ns"]) is int)
    except FileNotFoundError:
        require_review(not path.is_symlink(), f"invalid review registry: {path}")
        return {"reviewers": [], "gates": {}}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        valid = False
    require_review(valid, f"invalid review registry: {path}")
    return registry


def update_reviews(orch_dir: Path, change: Callable[[dict[str, Any]], Any]) -> Any:
    with (orch_dir / "tasks.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        registry = load_reviews(orch_dir)
        result = change(registry)
        write_json_atomic(orch_dir / REVIEW_FILE, registry)
        return result


def require_review_dir(orch_dir: Path) -> None:
    require_review((orch_dir / "STATE.md").is_file() and (orch_dir / "reports").is_dir(),
                   "review requires a mounted orchestration directory with STATE.md and reports/")


def review_gate(registry: dict[str, Any], gate_id: str) -> dict[str, Any]:
    require_review(gate_id in registry["gates"], f"unknown review gate: {gate_id}")
    return registry["gates"][gate_id]


def fresh_review_report(path: Path, attempt: dict[str, Any]) -> bool:
    try:
        info = path.stat()
        return info.st_mtime_ns >= attempt["reserved_ns"] and info.st_size > 0 and path.is_file()
    except OSError:
        return False


def record_review(args: argparse.Namespace, gate: dict[str, Any], reports: Path) -> None:
    attempt = gate["assignments"].get(args.task)
    require_review(attempt and not attempt.get("released"), "no live reservation for this task")
    role, result = attempt["role"], args.result
    critical_result = result == "critical"
    sha = review_sha(args.sha) if args.sha else attempt["sha"]
    opened, fixed, critical = (set(review_ids(ids)) for ids in (args.open_ids, args.fixed_ids, args.critical_ids))
    entry = [result, sha, sorted(opened), sorted(fixed), sorted(critical)]
    key = "critical" if critical_result else "verdict"
    if key in attempt:
        require_review(attempt[key] == entry, "conflicting record for this reservation")
        return
    if result != "unavailable":
        require_review(fresh_review_report(reports / f"{args.task}.md", attempt), "fresh assigned report required")
    phase = gate["phase"]
    old_critical = set(gate["critical_ids"])
    critical_history = set(gate["critical_history"]) | critical
    if critical_result:
        require_review(sha == (gate["selected"] or gate["candidate"]) and critical and not (opened or fixed),
                       "critical evidence must apply to the active/selected SHA and name Critical IDs")
        gate.update(phase="ESCALATED", selected="", critical_ids=sorted(old_critical | critical),
                    critical_history=sorted(critical_history), open_ids=sorted(set(gate["open_ids"]) | critical))
    elif role == "advisory":
        require_review(result == "unavailable" and sha == attempt["sha"] and not (opened or fixed or critical),
                       "advisory has no verdict; record only critical evidence or unavailability")
    elif phase == "ESCALATED" and result == "unavailable":
        require_review(attempt["round"] == gate["round"] and sha == attempt["sha"] and not (opened or fixed or critical),
                       "invalid unavailability for escalated gate")
    else:
        require_review(phase == REVIEW_PENDING[role] and attempt["round"] == gate["round"], "stale review result")
        if result == "verified":
            require_review(role == "fix" and args.sha and not (opened or fixed or critical), "verified needs the fix SHA")
            gate.update(candidate=sha, phase="DELTA_READY")
        else:
            require_review(sha == attempt["sha"], "result SHA differs from the reservation")
            if result == "unavailable":
                require_review(not (opened or fixed or critical), "unavailability cannot change findings")
                flags = ["REVIEW_UNAVAILABLE"]
                unreviewed = gate["reviewed"] and gate["candidate"] != gate["reviewed"]
                if role == "fix" or unreviewed:
                    flags.append("UNVERIFIED_FIX_DIFF")
                gate.update(phase="ESCALATED" if old_critical else "ACCEPTED_WITH_RISKS", flags=flags,
                            selected="" if old_critical else (gate["reviewed"] or gate["initial"]))
            else:
                require_review(role == "blocking" and result in ("pass", "fail"), "only blocking review can pass or fail")
                known = set(gate["frozen_ids"])
                new_ids = (opened | critical) - known
                require_review(not (fixed & (opened | critical)) and fixed <= known, "invalid fixed IDs")
                require_review(gate["round"] == 1 or all(item.startswith(f"D{gate['round']}-") for item in new_ids),
                               "new delta regressions require D<round>-<id> IDs")
                prior_open = set(gate["open_ids"])
                remaining = (prior_open | opened | critical_history) - fixed
                require_review(bool(remaining) == (result == "fail"), "PASS requires all open IDs verified; FAIL requires blockers")
                critical_left = critical_history - fixed
                non_converged = gate["round"] > 1 and result == "fail" and (
                    bool(prior_open - fixed) or len(remaining) >= len(prior_open))
                stop = gate["round"] == gate["cap"] or non_converged
                phase = ("ESCALATED" if critical_left and (stop or (gate["round"] > 1 and critical - old_critical))
                         else "ACCEPTED" if result == "pass" else "ACCEPTED_WITH_RISKS" if stop else "FIX_READY")
                gate.update(phase=phase, reviewed=sha, last_review=args.task,
                            frozen_ids=sorted(known | new_ids), open_ids=sorted(remaining), critical_ids=sorted(critical_left),
                            critical_history=sorted(critical_history), selected=sha if phase in REVIEW_CLOSED - {"ESCALATED"} else "")
                if non_converged:
                    gate.setdefault("flags", []).append("NON_CONVERGED")
    attempt[key] = entry


def cmd_review(args: argparse.Namespace, client: HerdrClient) -> int:
    orch_dir = resolve_orch_dir(args)
    require_review_dir(orch_dir)
    action = args.review_action
    if action == "list":
        registry = load_reviews(orch_dir)
        gates = {args.gate: review_gate(registry, args.gate)} if args.gate else registry["gates"]
        for gate_id, gate in gates.items():
            if args.gate or gate["phase"] not in REVIEW_CLOSED - {"ESCALATED"}:
                print(f"{gate_id} {gate['round']}/{gate['cap']} {gate['phase']} {gate['candidate']} "
                      f"reviewer={gate['reviewer']} selected={gate['selected'] or '-'} open={','.join(gate['open_ids']) or '-'} "
                      f"{' '.join(gate.get('flags', []))}".rstrip())
                if args.gate:
                    for task, attempt in gate["assignments"].items():
                        status = "released" if attempt.get("released") else attempt.get("verdict", ["reserved"])[0]
                        print(f"  {task} {attempt['role']} R{attempt['round']} {attempt['sha']} {status}")
        return 0
    if action == "record":
        update_reviews(orch_dir, lambda registry: record_review(args, review_gate(registry, args.gate), orch_dir / "reports"))
        return 0
    reviewer_agent = ready_target(client, args.pane) if action == "bind" else client.get_agent(args.reviewer)
    advisory_agent = client.get_agent(args.advisory) if action == "open" and args.advisory else None
    reviewer = reviewer_agent.pane_id
    advisory = advisory_agent.pane_id if advisory_agent else ""
    require_review(reviewer and (action != "open" or not args.advisory or advisory), "reviewer pane ID could not be resolved")

    def bind_or_open(registry: dict[str, Any]) -> None:
        if action == "open":
            for agent in (reviewer_agent, advisory_agent):
                if agent and agent.status not in ("idle", "done") and not (
                    agent.status == "working" and agent.pane_id in registry["reviewers"]
                ):
                    raise HerdrError(f"{agent.label} is {agent.status}; bind reviewers while idle",
                                     code="target_busy", returncode=3)
            members = review_ids(args.members)
            kind, _, unit = args.gate.partition(".")
            require_review(TASK_ID_RE.fullmatch(unit) and members and
                           (kind == "batch" or (kind == "task" and members == [unit])), "invalid gate or acceptance unit")
            gates = registry["gates"]
            require_review(args.gate not in gates and not any(set(members).intersection(gate["members"]) for gate in gates.values()),
                           "gate already exists or overlaps a registered acceptance unit")
            require_review(reviewer != advisory, "blocking and advisory panes must differ")
            sha = review_sha(args.sha)
            gates[args.gate] = dict(members=members, initial=sha, candidate=sha, reviewed="", selected="", last_review="",
                                   reviewer=reviewer, advisory=advisory, cap=args.cap, round=0, phase="READY",
                                   open_ids=[], critical_ids=[], critical_history=[], frozen_ids=[], assignments={})
        registry["reviewers"] = sorted(set(registry["reviewers"]) | ({reviewer, advisory} - {""}))

    update_reviews(orch_dir, bind_or_open)
    return 0


def check_review_dispatch(registry: dict[str, Any], task: str, pane: str, gated: bool) -> None:
    require_review(gated or pane not in registry["reviewers"], "bound reviewer requires gated dispatch")
    require_review(not any(task in gate["assignments"] for gate in registry["gates"].values()), "review task ID already used")


_REVIEW_SECTION_RE = re.compile(r"^<!--\s*SECTION:([A-Z0-9_]+)\s*-->$", re.M)


def _select_review_sections(raw: str, role: str, round_no: int) -> str:
    matches = list(_REVIEW_SECTION_RE.finditer(raw))
    if not matches:
        return raw.strip()
    sections: dict[str, str] = {}
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
        sections[match.group(1)] = raw[start:end].strip()
    branch = "ADVISORY" if role == "advisory" else ("R1" if round_no <= 1 else "R2")
    parts = [sections[key] for key in ("COMMON", branch) if sections.get(key)]
    return "\n".join(parts) if parts else raw.strip()


def reserve_review(args: argparse.Namespace, orch_dir: Path, pane: str) -> tuple[str, dict[str, Any]]:
    role = args.review_role
    reports = orch_dir / "reports"
    report = reports / f"{args.task}.md"

    def reserve(registry: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        check_review_dispatch(registry, args.task, pane, True)
        gate = review_gate(registry, args.review_gate)
        require_review(args.task not in load_tasks(orch_dir) and not os.path.lexists(report), "task or report already exists")
        require_review(gate["phase"] not in REVIEW_CLOSED, "review gate is closed")
        attempts = gate["assignments"]
        if role == "advisory":
            require_review(pane == gate["advisory"] and not any(a["role"] == role and not a.get("released") for a in attempts.values()),
                           "wrong advisory pane or advisory pass already used")
        else:
            require_review(gate["round"] < gate["cap"] and REVIEW_READY.get(gate["phase"]) == role, "review role not ready or cap reached")
            require_review(pane == gate["reviewer"] if role == "blocking" else pane not in registry["reviewers"],
                           "wrong pane for review role")
        require_review(pane and not any(entry["pane"] == pane and not (entry.get("released") or entry.get("verdict"))
                                       and not fresh_review_report(reports / f"{task}.md", entry)
                                       for row in registry["gates"].values() for task, entry in row["assignments"].items()),
                       "pane has an unresolved review assignment")
        round_no = max(1, gate["round"] + (role == "blocking"))
        attempt = dict(role=role, pane=pane, round=round_no, sha=gate["candidate"], reserved_ns=time.time_ns())
        template = "coder-fix-prompt.md" if role == "fix" else "reviewer-prompt.md"
        raw_instructions = render_reference(template, "", {}).strip()
        instructions = raw_instructions if role == "fix" else _select_review_sections(raw_instructions, role, round_no)
        require_review(instructions, f"missing review prompt template: {template}")
        prior = (reports / f"{gate['last_review']}.md").as_posix() if gate["last_review"] else ""
        first = next(((reports / f"{task}.md").as_posix() for task, entry in attempts.items()
                      if entry["role"] == "blocking" and entry["round"] == 1 and entry.get("verdict")), "")
        meta = [f"Gate: {args.review_gate}", f"role: {role}", f"review_round: {round_no}", f"SHA: {attempt['sha']}"]
        if gate["initial"] and gate["initial"] != attempt["sha"]:
            meta.append(f"Init: {gate['initial']}")
        if gate["reviewed"] and gate["reviewed"] != attempt["sha"]:
            meta.append(f"Prev: {gate['reviewed']}")
        header_lines = [" | ".join(meta)]
        id_parts: list[str] = []
        if gate["open_ids"]:
            id_parts.append(f"Open: {', '.join(gate['open_ids'])}")
        if role == "blocking" and gate["frozen_ids"]:
            id_parts.append(f"Frozen: {', '.join(gate['frozen_ids'])}")
        if gate["critical_history"]:
            id_parts.append(f"Verify Critical: {', '.join(gate['critical_history'])}")
        if id_parts:
            header_lines.append(" | ".join(id_parts))
        if first and prior and first != prior:
            header_lines.append(f"R1: {first} | Prior: {prior}")
        elif prior:
            header_lines.append(f"Prior: {prior}")
        elif first:
            header_lines.append(f"R1: {first}")
        header = "\n".join(header_lines) + f"\n\n{instructions}"
        attempts[args.task] = attempt
        if role != "advisory":
            gate.update(round=round_no, phase=REVIEW_PENDING[role])
        return header, attempt

    if args.dry_run:
        return reserve(load_reviews(orch_dir))
    return update_reviews(orch_dir, reserve)


def release_review(orch_dir: Path, args: argparse.Namespace, reservation: dict[str, Any]) -> None:
    def release(registry: dict[str, Any]) -> None:
        gate = review_gate(registry, args.review_gate)
        attempt = gate["assignments"][args.task]
        if attempt == reservation and not attempt.get("released"):
            attempt["released"] = True
            if gate["phase"] == REVIEW_PENDING.get(attempt["role"]):
                if attempt["role"] == "blocking":
                    gate["round"] -= 1
                    gate["phase"] = "DELTA_READY" if gate["round"] else "READY"
                else:
                    gate["phase"] = "FIX_READY"

    update_reviews(orch_dir, release)


def cmd_dispatch(args: argparse.Namespace, client: HerdrClient) -> int:
    if not TASK_ID_RE.fullmatch(args.task):
        print("Error: --task must match [A-Za-z0-9][A-Za-z0-9._-]*", file=sys.stderr)
        return 2
    if args.prompt and args.prompt_file:
        print("Error: use either --prompt or --prompt-file", file=sys.stderr)
        return 2
    orch_dir = resolve_orch_dir(args)
    reports_dir = orch_dir / "reports"
    local_tasks = not args.machine or orch_dir.is_dir()
    gated = bool(args.review_gate)
    require_review(gated == bool(args.review_role), "--review-gate and --review-role must be supplied together")
    if gated:
        require_review_dir(orch_dir)

    if args.prompt_file:
        try:
            prompt_text = Path(args.prompt_file).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            print(f"Error: cannot read --prompt-file: {exc}", file=sys.stderr)
            return 2
    else:
        prompt_text = args.prompt or ""
    if not prompt_text.strip():
        print("Error: --prompt or --prompt-file must provide non-empty text", file=sys.stderr)
        return 2

    registry = load_reviews(orch_dir) if local_tasks else {"reviewers": [], "gates": {}}
    if args.dry_run:
        agent = client.get_agent(args.worker) if gated or registry["reviewers"] else None
    else:
        agent = ready_target(client, args.worker, args.force and not gated)
    if gated:
        header, reservation = reserve_review(args, orch_dir, agent.pane_id)
        prompt_text = f"{header}\n\n{prompt_text}"
    else:
        check_review_dispatch(registry, args.task, agent.pane_id if agent else "", False)
    full_prompt = build_worker_prompt(prompt_text, args.task, reports_dir)
    if args.dry_run:
        print(f"[dry-run] target={args.worker} task={args.task}")
        print(full_prompt)
        return 0

    if not args.machine:
        reports_dir.mkdir(parents=True, exist_ok=True)
    dispatched_at = time.time()
    report_path = reports_dir / f"{args.task}.md"
    previous_entries: dict[str, dict[str, Any] | None] = {}
    if local_tasks:
        def record(tasks: dict[str, dict[str, Any]]) -> None:
            nonlocal dispatched_at
            if not gated:
                check_review_dispatch(load_reviews(orch_dir), args.task, agent.pane_id, False)
            dispatched_at = time.time()
            try:
                previous_mtime = report_path.stat().st_mtime_ns
            except OSError:
                previous_mtime = None
            previous_entries[args.task] = dict(tasks[args.task]) if args.task in tasks else None
            for task_id, entry in tasks.items():
                if task_id != args.task and entry.get("state") == "dispatched" and (
                    entry.get("pane_id") == agent.pane_id or entry.get("worker") == args.worker
                ):
                    previous_entries[task_id] = dict(entry)
                    entry["state"] = "superseded"
            tasks[args.task] = {
                "worker": args.worker, "pane_id": agent.pane_id,
                "workspace_id": agent.workspace_id,
                "dispatched_at": dispatched_at, "report_path": str(report_path),
                "state": "dispatched", "acked_at": None,
                "baseline_state_change_seq": agent.state_change_seq,
                "prev_report_mtime_ns": previous_mtime,
            }
        mutate_tasks(orch_dir, record)
    try:
        client.prompt_agent(agent.pane_id if gated else args.worker, full_prompt, verify=True)
    except HerdrError as exc:
        pre_send = exc.code in ("binary_not_found", "prompt_too_large", "not_found")
        if local_tasks and (not gated or pre_send):
            def rollback(tasks: dict[str, dict[str, Any]]) -> None:
                current = tasks.get(args.task)
                if current and current.get("dispatched_at") == dispatched_at:
                    for task_id, old in previous_entries.items():
                        if old is None:
                            tasks.pop(task_id, None)
                        elif task_id == args.task or tasks.get(task_id, {}).get("state") == "superseded":
                            tasks[task_id] = old
            mutate_tasks(orch_dir, rollback)
        if gated and pre_send:
            release_review(orch_dir, args, reservation)
        if exc.code in ("agent_prompt_stalled", "timeout"):
            print(f"Error: {exc}", file=sys.stderr)
            return 4
        if exc.code == "agent_blocked":
            print(f"Error: {args.worker} is blocked; inspect with herdr agent read --source visible", file=sys.stderr)
            return 3
        raise
    print(f"Dispatched {args.task} -> {args.worker} (report: {(reports_dir / (args.task + '.md')).as_posix()})")
    return 0


def cli_parts() -> list[str]:
    # Commands run *inside* a Herdr pane, whose environment already targets that pane's session.
    # Passing --session there would also disable $HERDR_WORKSPACE_ID scoping, so it is omitted.
    return [resolve_cli_command()]


def build_resume_message(orch_dir: Path, manager: str, extra: str = "") -> str:
    state_path = orch_dir / "STATE.md"
    cli = cli_parts()
    ensure_cli = shlex.join(cli + ["ensure-watcher", "--orch-dir", str(orch_dir), "--manager", manager])
    status_cli = shlex.join(cli + ["status", "--orch-dir", str(orch_dir), "--manager", manager])
    review_cli = shlex.join(cli + ["review", "list", "--orch-dir", str(orch_dir)])
    msg = (
        f"[orch-manager resume] Reload `orch-manager` skill if cleared; read `{state_path.as_posix()}` first, "
        f"run `{ensure_cli}`, `{status_cli}`, and `{review_cli}`; "
        f"read only new reports, update STATE.md, continue Next Action."
    )
    if extra:
        msg += f"\nNote: {extra.strip()}"
    return msg


def cmd_resume(args: argparse.Namespace, client: HerdrClient) -> int:
    orch_dir = resolve_orch_dir(args)
    state_path = orch_dir / "STATE.md"
    if not state_path.exists():
        print(f"Warning: {state_path} does not exist yet.", file=sys.stderr)
    msg = build_resume_message(orch_dir, args.manager, args.extra)
    reviewers = load_reviews(orch_dir)["reviewers"]
    if reviewers:
        require_review(client.get_agent(args.manager).pane_id not in reviewers, "cannot resume a bound reviewer pane")

    if args.dry_run:
        print(f"[dry-run] target={args.manager}")
        print(msg)
        return 0

    mgr = ready_target(client, args.manager, args.force)
    if not args.force:
        raw_screen = _read_visible_for_input_check(client, args.manager)
        if raw_screen is not None and raw_screen.strip():
            cstate = extract_composer_state(raw_screen, kind=mgr.kind)
            if cstate.has_text:
                raise HerdrError(
                    f"{args.manager} has unsent user input in composer; wait for it to clear or use --force",
                    code="target_composing",
                    returncode=3,
                )
            if not cstate.found:
                raise HerdrError(
                    f"{args.manager} composer is not recognized (possible modal/overlay); inspect the pane or use --force",
                    code="target_not_ready",
                    returncode=3,
                )
    try:
        client.prompt_agent(args.manager, msg, verify=True)
    except HerdrError as exc:
        if exc.code in ("agent_prompt_stalled", "timeout"):
            print(f"Error: {exc}", file=sys.stderr)
            return 4
        if exc.code == "agent_blocked":
            print(f"Error: {args.manager} is blocked; inspect with herdr agent read --source visible", file=sys.stderr)
            return 3
        raise
    print(f"Sent stateless resume prompt to {args.manager}")
    return 0


WATCHER_LABEL = "orch-watcher"


def watcher_daemon_orch_dir(proc: dict[str, Any]) -> Path | None:
    """Return the resolved --orch-dir of a long-running `herdr-orch-watch watch --notify` process."""
    argv = [str(a) for a in proc.get("argv") or []]
    if not any("herdr-orch-watch" in a for a in argv) or "watch" not in argv:
        return None
    if "--once" in argv or "--notify" not in argv:
        return None
    raw = ".orch"
    for i, arg in enumerate(argv):
        if arg == "--orch-dir" and i + 1 < len(argv):
            raw = argv[i + 1]
        elif arg.startswith("--orch-dir="):
            raw = arg.split("=", 1)[1]
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(proc.get("cwd") or ".") / path
    return path.resolve()


def watcher_pid_for_orch(info: dict[str, Any], orch_dir: Path) -> int | None:
    for proc in info.get("foreground_processes") or []:
        if isinstance(proc, dict) and watcher_daemon_orch_dir(proc) == orch_dir:
            pid = proc.get("pid")
            if isinstance(pid, int) and pid > 0:
                return pid
    return None


def pane_is_idle_shell(client: HerdrClient, pane_id: str) -> bool:
    try:
        info = client.pane_process_info(pane_id)
    except HerdrError:
        return False
    procs = info.get("foreground_processes") or []
    shell_pid = info.get("shell_pid")
    return not procs or info.get("foreground_process_group_id") == shell_pid


def pane_watcher_state(client: HerdrClient, pane_id: str, orch_dir: Path) -> str:
    """Classify a pane as `running` (our watcher), `idle_shell`, `busy` (other command) or `gone`."""
    try:
        info = client.pane_process_info(pane_id)
    except HerdrError:
        return "gone"
    procs = info.get("foreground_processes") or []
    if any(watcher_daemon_orch_dir(p) == orch_dir for p in procs if isinstance(p, dict)):
        return "running"
    shell_pid = info.get("shell_pid")
    if not procs or info.get("foreground_process_group_id") == shell_pid:
        return "idle_shell"
    return "busy"


def _stop_watcher_in_pane(client: HerdrClient, pane_id: str, orch_dir: Path, timeout_sec: float = 5.0) -> bool:
    try:
        info = client.pane_process_info(pane_id)
    except HerdrError:
        return False
    pid = watcher_pid_for_orch(info, orch_dir)
    if pid is not None and not client.machine and client.runner is default_runner:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    else:
        try:
            client._run_text(["pane", "send-keys", pane_id, "C-c"])
        except HerdrError:
            return False
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if pane_watcher_state(client, pane_id, orch_dir) == "idle_shell":
            return True
        time.sleep(0.2)
    return pane_watcher_state(client, pane_id, orch_dir) == "idle_shell"


def cmd_ensure_watcher(args: argparse.Namespace, client: HerdrClient) -> int:
    if args.machine:
        print("Error: ensure-watcher does not support --machine; start the watcher on that machine", file=sys.stderr)
        return 2
    orch_dir = resolve_orch_dir(args)
    if args.dry_run:
        return _ensure_watcher_locked(args, client, orch_dir)
    orch_dir.mkdir(parents=True, exist_ok=True)
    with (orch_dir / "watcher.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _ensure_watcher_locked(args, client, orch_dir)


def _ensure_watcher_locked(args: argparse.Namespace, client: HerdrClient, orch_dir: Path) -> int:
    record_path = orch_dir / "watcher.json"
    manager = args.manager or ("" if args.session else os.environ.get("HERDR_PANE_ID", ""))
    if not manager:
        print("Error: --manager is required outside a Herdr pane", file=sys.stderr)
        return 2
    mgr = client.get_agent(manager)
    if not args.dry_run:
        drift = manager_model_drift(client, orch_dir, mgr)
        if drift:
            print(f"Warning: {drift}", file=sys.stderr)

    record: dict[str, Any] = {}
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass

    extra_watch_args = [a for a in args.watch_args if a != "--"]
    command_parts = cli_parts() + ["watch", "--orch-dir", str(orch_dir), "--manager", manager, "--notify", manager]
    if extra_watch_args:
        command_parts += extra_watch_args
        command = shlex.join(command_parts)
    elif getattr(args, "restart", False) and isinstance(record.get("command"), str) and record["command"].strip():
        command = record["command"].strip()
    else:
        command = shlex.join(command_parts)

    restart = bool(getattr(args, "restart", False))
    reuse_pane: str | None = None
    recorded = str(record.get("pane_id") or "")
    if recorded:
        state = pane_watcher_state(client, recorded, orch_dir)
        if state == "running":
            if not restart:
                print(f"Watcher already running in {recorded} ({record_path})")
                return 0
            if args.dry_run:
                reuse_pane = recorded
            elif _stop_watcher_in_pane(client, recorded, orch_dir):
                reuse_pane = recorded
            else:
                print(f"Error: could not stop existing watcher in {recorded}", file=sys.stderr)
                return 5
        elif state == "idle_shell":
            reuse_pane = recorded

    if reuse_pane is None:
        for pane in client.list_panes(mgr.workspace_id or None):
            pid = str(pane.get("pane_id") or "")
            if pid and pid != recorded and pane_watcher_state(client, pid, orch_dir) == "running":
                if not restart:
                    if not args.dry_run:
                        write_json_atomic(record_path, {**record, "pane_id": pid, "manager": manager,
                                                        "adopted_at": time.time()})
                    print(f"Adopted already-running watcher in {pid} ({record_path})")
                    return 0
                if args.dry_run or _stop_watcher_in_pane(client, pid, orch_dir):
                    reuse_pane = pid
                    break

    if args.dry_run:
        where = reuse_pane or f"new background tab '{WATCHER_LABEL}' in workspace {mgr.workspace_id or '-'}"
        print(f"[dry-run] {where}: {command}")
        return 0

    # One pane per tab: never split the Manager's tab, which quickly runs out of space.
    pane_id = reuse_pane or client.create_tab(mgr.workspace_id, os.getcwd(), WATCHER_LABEL)
    try:
        client.rename_pane(pane_id, WATCHER_LABEL)
    except HerdrError:
        pass
    client.run_in_pane(pane_id, command)

    deadline = time.monotonic() + args.start_timeout
    while time.monotonic() < deadline:
        if pane_watcher_state(client, pane_id, orch_dir) == "running":
            write_json_atomic(record_path, {"pane_id": pane_id, "manager": manager, "command": command,
                                            "started_at": time.time()})
            print(f"Started watcher in {pane_id} ({record_path})")
            return 0
        time.sleep(0.5)
    print(f"Error: watcher did not start in {pane_id}; inspect with `herdr pane read {pane_id} --source visible`",
          file=sys.stderr)
    return 5


CLEAR_REQUEST = "clear_request.json"
CLEAR_REQUEST_LOCK = "clear_request.lock"
CLEAR_REQUEST_TTL = 600
CLEAR_RELAUNCH_LEASE = 120
KNOWN_AGENT_KINDS = ("copilot", "codex", "claude")
AGENT_NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
AGENT_NAME_MAX_LEN = 32
MAX_RELAUNCH_NAME_ATTEMPTS = 5
_PRE_SEND_EXIT_ERROR_CODES = ("binary_not_found", "not_found", "agent_blocked", "server_not_running")

# Confirmation dialogs a CLI opens in response to the watcher's own `/clear`: (pattern, keys, note).
# Copilot CLI asks "Cancel active schedules?" ("This will cancel N active schedules.") when /every,
# /after or manage_schedule prompts are active; the preselected first item is "Yes, clear and cancel
# schedules". The Manager asked for the clear and must have recorded schedules to recreate in
# STATE.md, so the watcher confirms it, notifies the user and tells the resumed Manager.
CLEAR_DIALOGS = [
    (re.compile(r"Cancel active schedules\?", re.I), ["enter"], "/clear cancelled active schedules"),
]
_CLEAR_SCHEDULE_COUNT_RE = re.compile(r"will cancel\s+(\d+)\s+active schedules?", re.I)
MAX_CLEAR_DIALOG_ANSWERS = 3
# After this long on an unrecognized post-/clear dialog, alert the user once instead of deferring silently.
CLEAR_MODAL_ALERT_SEC = 30.0


@dataclasses.dataclass(frozen=True)
class _ClearRequestToken:
    data: dict[str, Any]
    stat_key: tuple[int, int, int, int]


@dataclasses.dataclass
class RelaunchResult:
    ok: bool
    detail: str
    agent_name: str = ""
    destructive: bool = False


def _stat_key(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _read_clear_request_unlocked(path: Path) -> tuple[dict[str, Any], _ClearRequestToken] | None:
    try:
        with path.open("r", encoding="utf-8") as fh:
            st = os.fstat(fh.fileno())
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    sk = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    return data, _ClearRequestToken(data=copy.deepcopy(data), stat_key=sk)


def _read_clear_request(orch_dir: Path) -> tuple[dict[str, Any], _ClearRequestToken] | None:
    path = orch_dir / CLEAR_REQUEST
    if not path.is_file():
        return None
    with (orch_dir / CLEAR_REQUEST_LOCK).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _read_clear_request_unlocked(path)


def _write_clear_request(orch_dir: Path, payload: dict[str, Any]) -> _ClearRequestToken:
    orch_dir.mkdir(parents=True, exist_ok=True)
    path = orch_dir / CLEAR_REQUEST
    with (orch_dir / CLEAR_REQUEST_LOCK).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        write_json_atomic(path, payload)
        sk = _stat_key(path)
        assert sk is not None
        return _ClearRequestToken(data=copy.deepcopy(payload), stat_key=sk)


def _cas_write_clear_request(
    orch_dir: Path,
    expected: _ClearRequestToken,
    new_payload: dict[str, Any],
) -> _ClearRequestToken | None:
    path = orch_dir / CLEAR_REQUEST
    if not orch_dir.is_dir():
        return None
    with (orch_dir / CLEAR_REQUEST_LOCK).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = _read_clear_request_unlocked(path)
        if current is None:
            return None
        cur_data, cur_token = current
        if cur_token.stat_key != expected.stat_key or cur_data != expected.data:
            return None
        write_json_atomic(path, new_payload)
        sk = _stat_key(path)
        if sk is None:
            return None
        return _ClearRequestToken(data=copy.deepcopy(new_payload), stat_key=sk)


def _cas_unlink_clear_request(orch_dir: Path, expected: _ClearRequestToken) -> bool:
    path = orch_dir / CLEAR_REQUEST
    if not orch_dir.is_dir():
        return False
    with (orch_dir / CLEAR_REQUEST_LOCK).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = _read_clear_request_unlocked(path)
        if current is None:
            return False
        cur_data, cur_token = current
        if cur_token.stat_key != expected.stat_key or cur_data != expected.data:
            return False
        path.unlink(missing_ok=True)
        return True


def _is_valid_agent_name(name: str) -> bool:
    return bool(AGENT_NAME_RE.fullmatch(name))


def _normalize_agent_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw.lower()).strip("-_")
    return re.sub(r"-{2,}", "-", slug)


def _fit_agent_name(base: str, suffix: str = "") -> str:
    """Combine `base` and `suffix` into a valid Herdr agent name (`[a-z][a-z0-9_-]{0,31}`)."""
    clean_suffix = re.sub(r"[^a-z0-9_-]+", "-", suffix.lower())
    if len(clean_suffix) >= AGENT_NAME_MAX_LEN:
        clean_suffix = clean_suffix[: AGENT_NAME_MAX_LEN - 1]
    max_base = AGENT_NAME_MAX_LEN - len(clean_suffix)
    clean_base = _normalize_agent_slug(base)
    if not clean_base or not ("a" <= clean_base[0] <= "z"):
        clean_base = f"m-{clean_base}" if clean_base else "manager"
    head = clean_base[:max_base].rstrip("-_")
    if not head or not ("a" <= head[0] <= "z"):
        head = "m"
    return f"{head}{clean_suffix}"[:AGENT_NAME_MAX_LEN]


def choose_relaunch_agent_name(preferred: str | None, pane_id: str, taken: Iterable[str]) -> str:
    """Choose a valid Herdr agent name (`[a-z][a-z0-9_-]{0,31}`) not present in `taken`."""
    occupied = {name for name in taken if name} | {name.lower() for name in taken if name}
    raw_pref = (preferred or "").strip()
    pane_slug = _normalize_agent_slug(pane_id)
    pane_hash = hashlib.sha1((pane_id or "pane").encode("utf-8")).hexdigest()[:6]

    candidates: list[str] = []

    def add(name: str) -> None:
        if _is_valid_agent_name(name) and name not in candidates:
            candidates.append(name)

    if raw_pref and _is_valid_agent_name(raw_pref):
        add(raw_pref)

    base = _normalize_agent_slug(raw_pref) if raw_pref else ""
    if not base or not ("a" <= base[0] <= "z"):
        base = "manager"
    # Strip trailing numeric disambiguator so repeated relaunches do not chain -2-2-2.
    stem = re.sub(r"-\d+\Z", "", base) or base
    if not ("a" <= stem[0] <= "z"):
        stem = "manager"

    add(_fit_agent_name(base))
    add(_fit_agent_name(stem))
    if not raw_pref:
        add("manager")

    pane_qualified = stem
    if pane_slug:
        if stem == pane_slug or stem.endswith(f"-{pane_slug}"):
            pane_qualified = _fit_agent_name(stem)
        elif len(stem) + 1 + len(pane_slug) <= AGENT_NAME_MAX_LEN or len(pane_slug) <= 12:
            pane_qualified = _fit_agent_name(stem, f"-{pane_slug}")
        else:
            pane_qualified = _fit_agent_name(f"{stem}-{pane_slug}", f"-{pane_hash}")
        add(pane_qualified)
        if stem != "manager":
            if len("manager") + 1 + len(pane_slug) <= AGENT_NAME_MAX_LEN or len(pane_slug) <= 12:
                add(_fit_agent_name("manager", f"-{pane_slug}"))
            else:
                add(_fit_agent_name(f"manager-{pane_slug}", f"-{pane_hash}"))

    for cand in candidates:
        if cand not in occupied:
            return cand

    for idx in range(2, 1000):
        cand = _fit_agent_name(pane_qualified, f"-{idx}")
        if _is_valid_agent_name(cand) and cand not in occupied:
            return cand

    for idx in range(1, 1000):
        h = hashlib.sha1(f"{pane_id}:{raw_pref}:{idx}".encode("utf-8")).hexdigest()[:10]
        cand = f"manager-{h}"
        if cand not in occupied:
            return cand
    raise HerdrError(f"could not allocate unique agent name for {pane_id}", code="agent_name_taken")


def _list_taken_agent_names(client: HerdrClient) -> set[str]:
    """Return all agent names across active and idle records (including the target pane)."""
    try:
        return {a.name for a in client.list_agents() if a.name}
    except HerdrError:
        return set()


def _is_name_conflict_error(exc: HerdrError) -> bool:
    if exc.code == "agent_name_taken":
        return True
    msg = str(exc).lower()
    return "agent name" in msg and ("already used" in msg or "already taken" in msg or "already in use" in msg)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _clean_spec_token(raw: str) -> str:
    tok = raw.strip().strip("`").strip()
    if not tok or tok.lower() in ("-", "default", "none") or (tok.startswith("<") and tok.endswith(">")):
        return ""
    return tok


def _normalize_context_token(raw: str) -> str:
    tok = raw.strip().strip("`").strip().lower()
    if not tok or tok in ("-", "none") or (tok.startswith("<") and tok.endswith(">")):
        return ""
    if tok.startswith("long") or "1m" in tok:
        return "long"
    if tok.startswith("default"):
        return "default"
    return ""


def parse_state_pane_spec(state_path: Path, pane_id: str, name: str | None = None) -> dict[str, str]:
    """Read `Kind / Model / Effort / Context` for `pane_id` (or `name`) from `STATE.md` -> `## Panes`."""
    try:
        lines = state_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    in_panes = False
    name_idx = 0
    pane_idx = 1
    spec_idx: int | None = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            in_panes = stripped[3:].strip().lower().startswith("panes")
            spec_idx = None
            continue
        if not in_panes or not stripped.startswith("|"):
            continue
        cells = [c.strip().strip("`").strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 3:
            continue
        if all(not c or set(c) <= {"-", ":"} for c in cells):
            continue
        if spec_idx is None:
            lowered = [c.lower() for c in cells]
            for idx, col in enumerate(lowered):
                if col == "name":
                    name_idx = idx
                elif col in ("pane id", "pane"):
                    pane_idx = idx
                elif "model" in col:
                    spec_idx = idx
            if spec_idx is None and len(cells) >= 4:
                spec_idx = 3
            continue
        if max(name_idx, pane_idx, spec_idx) >= len(cells):
            continue
        row_name = cells[name_idx]
        row_pane = cells[pane_idx]
        matched = (pane_id and row_pane == pane_id) or (name and row_name == name)
        if not matched:
            continue
        parts = [p.strip() for p in cells[spec_idx].split("/")]
        spec: dict[str, str] = {}
        if len(parts) >= 1:
            kind = _clean_spec_token(parts[0]).lower()
            if kind in KNOWN_AGENT_KINDS:
                spec["kind"] = kind
        if len(parts) >= 2:
            model = _clean_spec_token(parts[1])
            if model:
                spec["model"] = model
        if len(parts) >= 3:
            effort = _clean_spec_token(parts[2])
            if effort:
                spec["effort"] = effort
        if len(parts) >= 4:
            ctx = _normalize_context_token(parts[3])
            if ctx:
                spec["context"] = ctx
        return spec
    return {}


def resolve_pane_spec(orch_dir: Path, mgr: AgentSnapshot, req: dict[str, Any] | None = None) -> dict[str, str]:
    """Resolve target `{kind, model, effort, context}` with priority: `req` > `workers.json` > `STATE.md`."""
    spec = parse_state_pane_spec(orch_dir / "STATE.md", mgr.pane_id, mgr.name)
    try:
        workers = json.loads((orch_dir / "workers.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        workers = {}
    if isinstance(workers, dict):
        for w_name, entry in workers.items():
            if not isinstance(entry, dict):
                continue
            if (mgr.name and w_name == mgr.name) or (mgr.pane_id and entry.get("pane_id") == mgr.pane_id):
                for key in ("kind", "model", "effort"):
                    val = _clean_spec_token(str(entry.get(key) or ""))
                    if val:
                        spec[key] = val
                ctx = _normalize_context_token(str(entry.get("context") or ""))
                if ctx:
                    spec["context"] = ctx
                break
    if req:
        for key in ("kind", "model", "effort"):
            val = _clean_spec_token(str(req.get(key) or ""))
            if val:
                spec[key] = val
        ctx = _normalize_context_token(str(req.get("context") or ""))
        if ctx:
            spec["context"] = ctx
    if not spec.get("kind") and mgr.kind in KNOWN_AGENT_KINDS:
        spec["kind"] = str(mgr.kind)
    return spec


def find_agent_process(info: dict[str, Any], preferred_kind: str = "") -> tuple[int | None, str, list[str]] | None:
    """Locate the foreground interactive agent CLI process `(pid, kind, argv)` in `pane_process_info`."""
    candidates: list[tuple[int | None, str, list[str]]] = []
    for proc in info.get("foreground_processes") or []:
        if not isinstance(proc, dict):
            continue
        argv = proc.get("argv")
        if not isinstance(argv, list) or not argv:
            continue
        str_argv = [str(x) for x in argv]
        head0 = Path(str_argv[0]).name
        if head0 in KNOWN_AGENT_KINDS:
            pid = proc.get("pid")
            candidates.append((pid if isinstance(pid, int) else None, head0, str_argv))
        elif head0.startswith(("node", "python")) and len(str_argv) >= 2:
            head1 = Path(str_argv[1]).name
            if head1 in KNOWN_AGENT_KINDS:
                pid = proc.get("pid")
                candidates.append((pid if isinstance(pid, int) else None, head1, str_argv[1:]))
    if not candidates:
        return None
    if preferred_kind:
        for cand in candidates:
            if cand[1] == preferred_kind:
                return cand
    return candidates[0]


def extract_argv_model_context(kind: str, argv: Sequence[str]) -> tuple[str, str]:
    """Return `(launch_model, launch_context)` parsed from an agent CLI `argv`."""
    model = ""
    context = ""
    raw = list(argv[1:])
    i = 0
    while i < len(raw):
        arg = raw[i]
        if arg in ("--model", "-m") and i + 1 < len(raw):
            model = raw[i + 1]
            i += 2
            continue
        if arg.startswith("--model="):
            model = arg.split("=", 1)[1]
        elif arg.startswith("-m="):
            model = arg.split("=", 1)[1]
        elif kind == "copilot":
            if arg == "--context" and i + 1 < len(raw):
                context = "long" if raw[i + 1] == "long_context" else ("default" if raw[i + 1] == "default" else "")
                i += 2
                continue
            if arg.startswith("--context="):
                val = arg.split("=", 1)[1]
                context = "long" if val == "long_context" else ("default" if val == "default" else "")
        elif kind == "codex":
            if arg == "-c" and i + 1 < len(raw):
                cfg = raw[i + 1]
                if cfg.startswith("model_context_window="):
                    try:
                        win = int(cfg.split("=", 1)[1])
                        context = "long" if win >= 500_000 else "default"
                    except ValueError:
                        pass
                    i += 2
                    continue
                if cfg.startswith("model="):
                    model = cfg.split("=", 1)[1].strip().strip("\"'")
                    i += 2
                    continue
        i += 1
    if kind == "copilot" and not context:
        context = "default"
    return model, context


def copilot_live_session(pid: int | None) -> tuple[str, str]:
    """Return `(session_id, current_model)` of a local Copilot CLI process.

    Copilot holds `session-state/<sid>/inuse.<pid>.lock` for its live session (the lock moves on
    `/clear`), and `events.jsonl` records `/model` switches that its launch argv does not show.
    """
    if not pid:
        return "", ""
    home = Path(os.environ.get("COPILOT_HOME") or "~/.copilot").expanduser()
    locks: list[tuple[float, Path]] = []
    for lock in home.glob(f"session-state/*/inuse.{pid}.lock"):
        try:
            locks.append((lock.stat().st_mtime, lock))
        except OSError:
            continue
    if not locks:
        return "", ""
    session_dir = max(locks)[1].parent
    model = ""
    try:
        with (session_dir / "events.jsonl").open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "selectedModel" not in line and "newModel" not in line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                data = event.get("data") if isinstance(event, dict) else None
                if not isinstance(data, dict):
                    continue
                etype = event.get("type")
                if etype in ("session.start", "session.resume") and data.get("selectedModel"):
                    model = str(data["selectedModel"])
                elif etype == "session.model_change" and data.get("newModel"):
                    model = str(data["newModel"])
    except OSError:
        pass
    return session_dir.name, model


def detect_live_model(client: HerdrClient, pane_id: str, kind_hint: str = "") -> tuple[str, str, str]:
    """Return `(kind, model, session_id)` for the agent CLI in `pane_id`.

    Uses the live Copilot session model when it can be read locally, else the CLI launch `--model`.
    """
    try:
        info = client.pane_process_info(pane_id)
    except HerdrError:
        return "", "", ""
    proc = find_agent_process(info, kind_hint)
    if proc is None:
        return "", "", ""
    pid, kind, argv = proc
    model, _ctx = extract_argv_model_context(kind, argv)
    session_id = ""
    if kind == "copilot" and not client.machine and client.runner is default_runner:
        session_id, live = copilot_live_session(pid)
        if live and live != "auto":
            model = live
    return kind, model, session_id


def manager_model_drift(client: HerdrClient, orch_dir: Path, mgr: AgentSnapshot) -> str:
    """Describe a mismatch between the Manager's live model and the one pinned in STATE.md/workers.json."""
    spec = resolve_pane_spec(orch_dir, mgr)
    kind, live, session_id = detect_live_model(client, mgr.pane_id, spec.get("kind") or mgr.kind or "")
    if not live:
        return ""
    target = mgr.name or mgr.pane_id
    desired = spec.get("model", "")
    if not desired:
        return (f"STATE.md `## Panes` pins no model for {target} (live: {kind} / {live}); fill in its "
                f"`Kind / Model / Effort / Context` so /clear and relaunches keep it")
    if desired == live:
        return ""
    relaunch = cli_parts() + ["request-clear", "--orch-dir", str(orch_dir), "--manager", target, "--relaunch-only"]
    relaunch += ["--resume-session", session_id or "<session-id>"]
    return (f"{target} runs model {live} but STATE.md/workers.json pin {desired}; to switch without losing "
            f"history run `{shlex.join(relaunch)}` (or fix STATE.md if {live} is intended)")


def rewrite_agent_args(
    kind: str,
    raw_args: Sequence[str],
    *,
    model: str = "",
    effort: str = "",
    context: str = "",
    resume_session: str = "",
) -> list[str]:
    """Rewrite an agent's CLI args with updated model/effort/context and clean session-resume flags."""
    preserved: list[str] = []
    args_list = list(raw_args)
    i = 0
    while i < len(args_list):
        arg = args_list[i]
        if arg in ("--continue",):
            i += 1
            continue
        if arg in ("--resume", "-r"):
            if i + 1 < len(args_list) and not args_list[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        if arg.startswith("--resume=") or arg.startswith("--session-id="):
            i += 1
            continue
        if arg == "--session-id":
            i += 2 if i + 1 < len(args_list) else 1
            continue
        if model and arg in ("--model", "-m"):
            i += 2 if i + 1 < len(args_list) else 1
            continue
        if model and (arg.startswith("--model=") or arg.startswith("-m=")):
            i += 1
            continue
        if model and kind == "codex" and arg == "-c" and i + 1 < len(args_list) and args_list[i + 1].startswith("model="):
            i += 2
            continue
        if effort:
            if kind == "copilot" and arg == "--reasoning-effort":
                i += 2 if i + 1 < len(args_list) else 1
                continue
            if kind == "copilot" and arg.startswith("--reasoning-effort="):
                i += 1
                continue
            if kind == "claude" and arg == "--effort":
                i += 2 if i + 1 < len(args_list) else 1
                continue
            if kind == "claude" and arg.startswith("--effort="):
                i += 1
                continue
            if kind == "codex" and arg == "-c" and i + 1 < len(args_list) and args_list[i + 1].startswith("model_reasoning_effort="):
                i += 2
                continue
        if context in ("default", "long") and kind == "copilot":
            if arg == "--context":
                i += 2 if i + 1 < len(args_list) else 1
                continue
            if arg.startswith("--context="):
                i += 1
                continue
        preserved.append(arg)
        i += 1

    head: list[str] = []
    if model:
        head += (["-m", model] if kind == "codex" else ["--model", model])
    if context == "long" and kind == "copilot":
        head += ["--context", "long_context"]
    if effort:
        if kind == "copilot":
            head += ["--reasoning-effort", effort]
        elif kind == "claude":
            head += ["--effort", effort]
        elif kind == "codex":
            head += ["-c", f"model_reasoning_effort={effort}"]

    tail: list[str] = []
    if resume_session:
        if kind == "copilot":
            tail.append(f"--resume={resume_session}")
        elif kind == "claude":
            tail.extend(["--resume", resume_session])
    return head + preserved + tail


def wait_until_agent_ready(
    client: HerdrClient,
    target: str,
    start_timeout: float,
    *,
    auto_dialogs: bool = True,
    wait: Callable[[float], Any] = time.sleep,
) -> tuple[bool, list[str], str]:
    handled: list[str] = []
    deadline = time.monotonic() + start_timeout
    while True:
        try:
            status = client.get_agent(target).status
        except HerdrError:
            status = "unknown"
        if status in ("idle", "done"):
            return True, handled, status
        screen = client.read_agent(target, source="visible") if status == "blocked" else ""
        dialog = next((d for d in STARTUP_DIALOGS if d[0].search(screen)), None) if screen else None
        if dialog and auto_dialogs and len(handled) < 6:
            client.send_keys(target, *dialog[1])
            handled.append(dialog[2])
            wait(2.0)
            continue
        if status == "blocked" or time.monotonic() >= deadline:
            excerpt = " // ".join(extract_tail_excerpt(screen, status="blocked")) if screen else status
            return False, handled, sanitize_for_agent_ui(excerpt)
        wait(1.0)


def _visible_excerpt(client: HerdrClient, target: str, max_lines: int = 4) -> str:
    try:
        screen = client.read_agent(target, source="visible")
    except HerdrError:
        return ""
    lines = extract_tail_excerpt(_ANSI_RE.sub("", screen), max_lines=max_lines, status="blocked") if screen.strip() else []
    return sanitize_for_agent_ui(" // ".join(lines))


def _relaunch_agent_in_place(
    client: HerdrClient,
    mgr: AgentSnapshot,
    kind: str,
    new_args: Sequence[str],
    *,
    proc_pid: int | None = None,
    wait: Callable[[float], Any] = time.sleep,
    start_timeout: float = 60.0,
) -> RelaunchResult:
    """Exit the running CLI in `mgr.pane_id` and start `kind` with `new_args` in the same pane."""
    try:
        client.prompt_agent(mgr.pane_id, "/exit", verify=False)
    except HerdrError as exc:
        if exc.code in _PRE_SEND_EXIT_ERROR_CODES:
            return RelaunchResult(False, f"could not send /exit to {mgr.pane_id}: {exc}", destructive=False)

    # Once /exit was sent (or its delivery outcome is uncertain), any later failure is destructive:
    # the original agent may have exited or be exiting, so the request must not re-kill the pane.
    local_os = not client.machine and client.runner is default_runner
    for _ in range(10):
        idle = pane_is_idle_shell(client, mgr.pane_id)
        alive = bool(proc_pid and local_os and _pid_alive(proc_pid))
        if idle and not alive:
            break
        wait(0.5)
    else:
        if proc_pid and local_os and _pid_alive(proc_pid):
            try:
                os.kill(proc_pid, signal.SIGTERM)
            except OSError:
                pass
            for _ in range(10):
                if pane_is_idle_shell(client, mgr.pane_id) and not _pid_alive(proc_pid):
                    break
                wait(0.5)

    if not pane_is_idle_shell(client, mgr.pane_id):
        excerpt = _visible_excerpt(client, mgr.pane_id)
        detail = f"pane {mgr.pane_id} did not return to idle shell after /exit"
        if excerpt:
            detail += f" (screen: {excerpt})"
        return RelaunchResult(False, detail, destructive=True)

    taken = _list_taken_agent_names(client)
    agent_name = ""
    for attempt in range(MAX_RELAUNCH_NAME_ATTEMPTS):
        if attempt > 0 and not pane_is_idle_shell(client, mgr.pane_id):
            return RelaunchResult(
                False,
                f"pane {mgr.pane_id} is no longer an idle shell before retry after name conflict",
                destructive=True,
            )
        try:
            agent_name = choose_relaunch_agent_name(mgr.name, mgr.pane_id, taken)
        except HerdrError as exc:
            return RelaunchResult(False, f"start_agent name allocation failed in {mgr.pane_id}: {exc}", destructive=True)
        try:
            client.start_agent(agent_name, kind, mgr.pane_id, new_args, timeout_ms=int(start_timeout * 1000))
            break
        except HerdrError as exc:
            if exc.code == "agent_not_ready":
                break
            if _is_name_conflict_error(exc):
                taken.add(agent_name)
                taken |= _list_taken_agent_names(client)
                if attempt + 1 >= MAX_RELAUNCH_NAME_ATTEMPTS:
                    return RelaunchResult(
                        False,
                        f"start_agent name conflict in {mgr.pane_id} after {MAX_RELAUNCH_NAME_ATTEMPTS} attempts: {exc}",
                        destructive=True,
                    )
                continue
            return RelaunchResult(False, f"start_agent failed in {mgr.pane_id}: {exc}", destructive=True)

    try:
        ok, _handled, detail = wait_until_agent_ready(client, mgr.pane_id, start_timeout, auto_dialogs=True, wait=wait)
    except HerdrError as exc:
        return RelaunchResult(
            False,
            f"wait after relaunch failed in {mgr.pane_id}: {exc}",
            agent_name=agent_name,
            destructive=True,
        )
    if not ok:
        return RelaunchResult(
            False,
            f"{mgr.pane_id} not ready after relaunch: {detail}",
            agent_name=agent_name,
            destructive=True,
        )
    return RelaunchResult(
        True,
        f"relaunched {mgr.pane_id} as {agent_name} ({kind} {shlex.join(new_args)})",
        agent_name=agent_name,
        destructive=True,
    )


def relaunch_agent_in_place(
    client: HerdrClient,
    mgr: AgentSnapshot,
    kind: str,
    new_args: Sequence[str],
    *,
    proc_pid: int | None = None,
    wait: Callable[[float], Any] = time.sleep,
    start_timeout: float = 60.0,
) -> tuple[bool, str]:
    """Exit the running CLI in `mgr.pane_id` and start `kind` with `new_args` in the same pane."""
    res = _relaunch_agent_in_place(
        client, mgr, kind, new_args, proc_pid=proc_pid, wait=wait, start_timeout=start_timeout
    )
    return res.ok, res.detail


def _notify_clear(client: HerdrClient, title: str, body: str) -> None:
    try:
        client.show_notification(title, body=body, sound="request")
    except HerdrError:
        pass


def _handle_post_clear_screen(
    client: HerdrClient,
    orch_dir: Path,
    req: dict[str, Any],
    token: _ClearRequestToken,
    target: str,
    manager: str,
    kind: str | None,
    status: str,
    now_wall: float,
) -> tuple[tuple[str, str] | None, dict[str, Any], _ClearRequestToken]:
    """Answer known confirmation dialogs after our `/clear`, or alert once on an unknown one.

    Returns `(outcome, req, token)`; `outcome` is None when the resume flow may continue.
    """
    raw = _read_visible_for_input_check(client, target)
    if raw is None or not raw.strip():
        if status == "blocked":
            return ("waiting", f"clear resume waiting: {target} is blocked"), req, token
        return None, req, token
    if extract_composer_state(raw, kind=kind).found and status != "blocked":
        return None, req, token

    plain = _ANSI_RE.sub("", raw)
    answered = int(req.get("dialogs_answered") or 0)
    for pattern, keys, note in CLEAR_DIALOGS:
        if answered >= MAX_CLEAR_DIALOG_ANSWERS or not pattern.search(plain):
            continue
        count = _CLEAR_SCHEDULE_COUNT_RE.search(plain)
        if count:
            note = f"{note} ({count.group(1)})"
        try:
            client.send_keys(target, *keys)
        except HerdrError as exc:
            return ("error", f"clear: could not answer dialog on {target} ({note}): {exc}"), req, token
        notes = [str(n) for n in req.get("clear_notes") or []]
        if note not in notes:
            notes.append(note)
        new_req = {**req, "dialogs_answered": answered + 1, "clear_notes": notes}
        new_token = _cas_write_clear_request(orch_dir, token, new_req)
        if new_token is None:
            return ("waiting", "clear request superseded while answering a dialog"), req, token
        _notify_clear(client, f"orch-watch: {manager} /clear", f"{note}; the resumed Manager will be told to recreate them from STATE.md.")
        return ("waiting", f"clear: answered CLI dialog on {target}: {note}"), new_req, new_token

    excerpt = sanitize_for_agent_ui(" // ".join(extract_tail_excerpt(plain, status="blocked"))) or "unrecognized screen"
    try:
        since = now_wall - float(req.get("cleared_at") or req.get("requested_at") or now_wall)
    except (TypeError, ValueError):
        since = 0.0
    if since >= CLEAR_MODAL_ALERT_SEC and not req.get("modal_alerted"):
        new_req = {**req, "modal_alerted": True}
        new_token = _cas_write_clear_request(orch_dir, token, new_req)
        if new_token is None:
            return ("waiting", "clear request superseded while alerting"), req, token
        req, token = new_req, new_token
        _notify_clear(
            client,
            f"orch-watch: {manager} needs you",
            f"/clear left a dialog open on {target}: {excerpt}. Answer it in that pane; the watcher then resumes the Manager.",
        )
    if req.get("modal_alerted"):
        return ("waiting", f"clear resume blocked by a dialog on {target} (user notified): {excerpt}"), req, token
    if status == "blocked":
        return ("waiting", f"clear resume waiting: dialog on {target}: {excerpt}"), req, token
    return None, req, token


def process_clear_request(
    client: HerdrClient,
    orch_dir: Path,
    wait: Callable[[float], Any] = time.sleep,
    *,
    input_guard: InputGuardState | None = None,
    now: float | None = None,
    quiet_sec: float = DEFAULT_INPUT_QUIET_SEC,
    draft_idle_sec: float = DEFAULT_DRAFT_IDLE_SEC,
    recheck_delay: float = DEFAULT_INPUT_RECHECK_SEC,
) -> tuple[str, str]:
    """Execute a Manager's `request-clear` (or `--relaunch-only`) once its current turn ends.

    If `STATE.md` / `workers.json` / `--model` specifies a model (or context) that differs from a
    known CLI launch `--model` / `--context`, the CLI is relaunched in-place with updated flags so
    `/clear` never reverts to a stale launch flag. When the CLI launch `--model` is unknown (absent
    from argv or unreadable), we avoid destructive relaunch and apply `/model <id>` after `/clear`
    where supported (or relaunch only on an explicit `--model` request for CLIs without `/model`).
    """
    loaded = _read_clear_request(orch_dir)
    if loaded is None:
        return "none", ""
    req, token = loaded
    guard = input_guard if input_guard is not None else InputGuardState()
    now_wall = time.time()
    try:
        requested_at = float(req.get("requested_at") or 0)
    except (TypeError, ValueError):
        requested_at = 0.0
    phase = str(req.get("phase") or "requested")

    if phase == "failed":
        try:
            failed_at = float(req.get("failed_at") or requested_at)
        except (TypeError, ValueError):
            failed_at = requested_at
        if now_wall - failed_at > CLEAR_REQUEST_TTL:
            _cas_unlink_clear_request(orch_dir, token)
        return "none", ""

    if phase == "relaunching":
        rpid = req.get("relaunch_pid")
        try:
            rstart = float(req.get("relaunch_started_at") or requested_at)
        except (TypeError, ValueError):
            rstart = requested_at
        if isinstance(rpid, int) and rpid > 0 and rpid != os.getpid() and _pid_alive(rpid) and (now_wall - rstart) < CLEAR_RELAUNCH_LEASE:
            return "waiting", f"relaunch already in progress (pid {rpid})"
        aborted = {
            **req,
            "phase": "failed",
            "failed_at": now_wall,
            "error": "previous relaunch did not complete",
        }
        if _cas_write_clear_request(orch_dir, token, aborted) is None:
            return "waiting", "clear request superseded by newer request"
        return "error", f"clear relaunch for {req.get('manager') or '-'} did not complete; marked failed so new sessions are not killed"

    manager = str(req.get("manager") or "")
    if not manager:
        _cas_unlink_clear_request(orch_dir, token)
        return "error", "clear request without manager discarded"
    if now_wall - requested_at > CLEAR_REQUEST_TTL:
        # Never hold wakeups forever (e.g. Herdr misreports the Manager as working).
        if not _cas_unlink_clear_request(orch_dir, token):
            return "waiting", "clear request superseded by newer request"
        return "error", f"clear request for {manager} expired after {CLEAR_REQUEST_TTL}s; wakeups resume"

    lookup_target = str(req.get("pane_id") or manager) if phase == "relaunched" else manager
    try:
        mgr = client.get_agent(lookup_target)
    except HerdrError as exc:
        return "error", f"clear: manager lookup failed: {exc}"
    # After our own /clear a CLI confirmation dialog can make Herdr report the pane as blocked.
    post_clear = phase in ("cleared", "model_set", "relaunched")
    if (mgr.status not in ("idle", "done") and not (post_clear and mgr.status == "blocked")) or time.time() - requested_at < 2:
        if mgr.status not in ("idle", "done"):
            guard.reset(keep_stashed=True)
        return "waiting", f"clear requested; waiting for {manager} to finish its turn"

    spec = resolve_pane_spec(orch_dir, mgr, req)
    desired_kind = spec.get("kind") or (mgr.kind or "")
    desired_model = spec.get("model", "")
    desired_effort = spec.get("effort", "")
    desired_context = spec.get("context", "")

    proc_info: tuple[int | None, str, list[str]] | None = None
    launch_model = ""
    launch_context = ""
    try:
        pinfo = client.pane_process_info(mgr.pane_id)
        proc_info = find_agent_process(pinfo, desired_kind)
        if proc_info is not None:
            launch_model, launch_context = extract_argv_model_context(proc_info[1], proc_info[2])
    except HerdrError:
        proc_info = None

    effective_kind = proc_info[1] if proc_info is not None else desired_kind
    mgr_for_guard = dataclasses.replace(mgr, kind=effective_kind or mgr.kind)
    stashed_path: Path | None = guard.stashed_draft.path if guard.stashed_draft is not None else None

    def ensure_input_idle(check_target: str, label: str) -> tuple[bool, str]:
        nonlocal stashed_path
        ready, defer_reason, sp = check_pane_input_ready(
            client,
            mgr_for_guard,
            check_target,
            guard,
            orch_dir=orch_dir,
            allow_stash=True,
            now=now,
            quiet_sec=quiet_sec,
            draft_idle_sec=draft_idle_sec,
            recheck_delay=recheck_delay,
            wait=wait,
            context_label=label,
            pending_summary=f"pending {label}",
        )
        if sp is not None:
            stashed_path = sp
        return ready, defer_reason

    mode = str(req.get("mode") or "clear")
    if mode == "relaunch":
        if proc_info is None:
            return "error", f"relaunch: could not inspect CLI argv for {mgr.pane_id}"
        ready, defer_reason = ensure_input_idle(mgr.pane_id, "relaunch")
        if not ready:
            return "waiting", defer_reason
        proc_pid, proc_kind, proc_argv = proc_info
        new_args = rewrite_agent_args(
            proc_kind,
            proc_argv[1:],
            model=desired_model,
            effort=desired_effort,
            context=desired_context,
            resume_session=str(req.get("resume_session") or ""),
        )
        relaunching_req = {
            **req,
            "phase": "relaunching",
            "pane_id": mgr.pane_id,
            "relaunch_pid": os.getpid(),
            "relaunch_started_at": time.time(),
        }
        relaunching_token = _cas_write_clear_request(orch_dir, token, relaunching_req)
        if relaunching_token is None:
            return "waiting", "clear request superseded by newer request"
        token = relaunching_token
        res = _relaunch_agent_in_place(client, mgr, proc_kind, new_args, proc_pid=proc_pid, wait=wait)
        guard.reset(keep_stashed=True)
        if not res.ok:
            if res.destructive:
                _cas_write_clear_request(
                    orch_dir,
                    token,
                    {**relaunching_req, "phase": "failed", "failed_at": time.time(), "error": res.detail},
                )
                _notify_clear(client, f"orch-watch: {manager} relaunch failed", res.detail)
            else:
                _cas_write_clear_request(orch_dir, token, req)
            return "error", f"relaunch: {res.detail}"
        _cas_unlink_clear_request(orch_dir, token)
        return "done", res.detail

    explicit_req_model = bool(_clean_spec_token(str(req.get("model") or "")))
    can_slash_model = effective_kind in ("copilot", "claude")
    known_model_mismatch = bool(desired_model and launch_model and launch_model != desired_model)
    unknown_launch_model = bool(desired_model and not launch_model)
    context_mismatch = bool(desired_context and launch_context and launch_context != desired_context)
    relaunch_for_model = known_model_mismatch or (
        unknown_launch_model and explicit_req_model and not can_slash_model
    )
    should_relaunch = (relaunch_for_model or context_mismatch) and proc_info is not None and not client.machine
    need_slash_model = bool(desired_model and launch_model != desired_model and can_slash_model)

    if phase not in ("cleared", "relaunched", "model_set"):
        ready, defer_reason = ensure_input_idle(mgr.pane_id if should_relaunch else manager, "clear")
        if not ready:
            return "waiting", defer_reason
        if should_relaunch:
            assert proc_info is not None
            proc_pid, proc_kind, proc_argv = proc_info
            new_args = rewrite_agent_args(
                proc_kind,
                proc_argv[1:],
                model=desired_model,
                effort=desired_effort,
                context=desired_context,
                resume_session="",
            )
            relaunching_req = {
                **req,
                "phase": "relaunching",
                "pane_id": mgr.pane_id,
                "relaunch_pid": os.getpid(),
                "relaunch_started_at": time.time(),
            }
            relaunching_token = _cas_write_clear_request(orch_dir, token, relaunching_req)
            if relaunching_token is None:
                return "waiting", "clear request superseded by newer request"
            token = relaunching_token
            res = _relaunch_agent_in_place(client, mgr, proc_kind, new_args, proc_pid=proc_pid, wait=wait)
            guard.reset(keep_stashed=True)
            if not res.ok:
                if res.destructive:
                    _cas_write_clear_request(
                        orch_dir,
                        token,
                        {**relaunching_req, "phase": "failed", "failed_at": time.time(), "error": res.detail},
                    )
                    _notify_clear(client, f"orch-watch: {manager} relaunch failed", res.detail)
                else:
                    _cas_write_clear_request(orch_dir, token, req)
                return "error", f"clear relaunch failed: {res.detail}"
            phase = "relaunched"
            req = {**relaunching_req, "phase": phase, "cleared_at": time.time()}
            if res.agent_name:
                req["agent_name"] = res.agent_name
            next_token = _cas_write_clear_request(orch_dir, token, req)
            if next_token is None:
                return "waiting", "clear request superseded after relaunch"
            token = next_token
            wait(1.0)
        else:
            try:
                client.prompt_agent(manager, "/clear", verify=False)
            except HerdrError as exc:
                return "error", f"clear: /clear failed: {exc}"
            guard.reset(keep_stashed=True)
            phase = "cleared"
            req = {**req, "phase": phase, "cleared_at": time.time()}
            next_token = _cas_write_clear_request(orch_dir, token, req)
            if next_token is None:
                return "waiting", "clear request superseded after /clear"
            token = next_token
            wait(3.0)

    if phase in ("cleared", "model_set", "relaunched"):
        screen_target = mgr.pane_id if phase == "relaunched" else manager
        outcome, req, token = _handle_post_clear_screen(
            client, orch_dir, req, token, screen_target, manager, effective_kind or mgr.kind, mgr.status, now_wall
        )
        if outcome is not None:
            if outcome[0] == "waiting":
                guard.reset(keep_stashed=True)
            return outcome

    if phase == "cleared" and need_slash_model:
        ready, defer_reason = ensure_input_idle(manager, "clear /model")
        if not ready:
            return "waiting", defer_reason
        try:
            client.prompt_agent(manager, f"/model {desired_model}", verify=False)
        except HerdrError as exc:
            return "error", f"clear: /model {desired_model} failed: {exc}"
        guard.reset(keep_stashed=True)
        phase = "model_set"
        req = {**req, "phase": phase}
        next_token = _cas_write_clear_request(orch_dir, token, req)
        if next_token is None:
            return "waiting", "clear request superseded after /model"
        token = next_token
        wait(2.0)

    target = mgr.pane_id if phase == "relaunched" else manager
    ready, defer_reason = ensure_input_idle(target, "clear resume")
    if not ready:
        return "waiting", defer_reason
    extra = "auto-cleared as requested."
    clear_notes = [str(n) for n in req.get("clear_notes") or []]
    if clear_notes:
        extra += (
            f" Watcher confirmed /clear dialog(s): {'; '.join(clear_notes)}; "
            "recreate needed schedules from STATE.md Next Action."
        )
    if stashed_path is not None:
        extra += f" Idle draft stashed at {stashed_path.as_posix()} (restores when idle)."
    msg = build_resume_message(orch_dir, target, extra)
    try:
        client.prompt_agent(target, msg, verify=True)
    except HerdrError as exc:
        return "error", f"clear: resume prompt failed (will retry): {exc}"
    guard.reset(keep_stashed=True)
    _cas_unlink_clear_request(orch_dir, token)
    if desired_model and unknown_launch_model and phase == "cleared" and not can_slash_model:
        suffix = f" (launch model unknown; desired={desired_model} unverified)"
    elif desired_model:
        suffix = f" (model={desired_model})"
    else:
        suffix = ""
    return "done", f"cleared and resumed {manager}{suffix}"


def cmd_request_clear(args: argparse.Namespace, client: HerdrClient) -> int:
    orch_dir = resolve_orch_dir(args)
    manager = args.manager or ("" if args.session else os.environ.get("HERDR_PANE_ID", ""))
    if not manager:
        print("Error: --manager is required outside a Herdr pane", file=sys.stderr)
        return 2
    try:
        record = json.loads((orch_dir / "watcher.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        record = {}
    pane = str(record.get("pane_id") or "")
    if not pane or pane_watcher_state(client, pane, orch_dir) != "running":
        print("Error: no running watcher executes clear requests; run `ensure-watcher` first", file=sys.stderr)
        return 3
    relaunch_only = bool(getattr(args, "relaunch_only", False))
    if not relaunch_only:
        state_path = orch_dir / "STATE.md"
        try:
            age = time.time() - state_path.stat().st_mtime
        except OSError:
            age = float("inf")
        if age > 600:
            print(f"Warning: {state_path} was not updated in the last 10 minutes; update it before ending this turn.",
                  file=sys.stderr)
    payload: dict[str, Any] = {
        "request_id": uuid.uuid4().hex,
        "manager": manager,
        "requested_at": time.time(),
        "reason": args.reason,
        "phase": "requested",
        "mode": "relaunch" if relaunch_only else "clear",
    }
    for key in ("model", "effort", "context", "resume_session"):
        val = getattr(args, key, "") or ""
        if val:
            payload[key] = val
    if not payload.get("model"):
        try:
            mgr = client.get_agent(manager)
        except HerdrError:
            mgr = None
        if mgr is not None and not resolve_pane_spec(orch_dir, mgr).get("model"):
            # Without a pinned model a relaunch or `/clear` may fall back to the CLI's launch/default model.
            _kind, live_model, _sid = detect_live_model(client, mgr.pane_id, mgr.kind or "")
            if live_model and live_model != "auto":
                payload["model"] = live_model
                print(f"Note: STATE.md pins no model for {manager}; pinned its live model {live_model} for this clear. "
                      f"Record it in STATE.md `## Panes` (Kind / Model / Effort / Context).", file=sys.stderr)
        elif mgr is not None:
            drift = manager_model_drift(client, orch_dir, mgr)
            if drift:
                print(f"Warning: {drift}", file=sys.stderr)
    _write_clear_request(orch_dir, payload)
    if relaunch_only:
        print(f"Relaunch requested for {manager}. End your turn now: the watcher will relaunch the CLI in-place with updated flags.")
    else:
        print(f"Clear requested for {manager}. End your turn now: the watcher will run /clear and send the resume prompt.")
    return 0


# Optional: path to a Codex model catalog JSON that declares ~1M context windows. Codex's built-in
# catalog may cap some models below 1M, so `--context long` also passes this file when set.
CODEX_CATALOG_ENV = "ORCH_CODEX_MODEL_CATALOG"

# Known startup dialogs that block a freshly started agent: (screen pattern, keys, description).
# Only dialogs that merely confirm the worker may operate in its own working directory or skip an
# update are answered automatically; anything else is reported for the Manager/user to decide.
STARTUP_DIALOGS = [
    (re.compile(r"Update available", re.I), ["esc"], "skipped CLI update prompt"),
    (re.compile(r"Do you trust the files in this folder\?", re.I), ["enter"], "trusted folder for this session"),
    (re.compile(r"Trust and continue", re.I), ["enter"], "trusted folder"),
    (re.compile(r"hooks? needs? review", re.I), ["esc"], "closed hook review (hooks stay inactive)"),
]


def build_agent_args(kind: str, model: str, effort: str, context: str, permissions: str) -> tuple[list[str], list[str]]:
    """Map neutral worker settings to each agent CLI's flags. Returns (args, notes)."""
    args: list[str] = []
    notes: list[str] = []
    if kind == "copilot":
        args += ["--model", model] if model else []
        args += ["--reasoning-effort", effort] if effort else []
        args += ["--context", "long_context"] if context == "long" else []
        args += ["--allow-all"] if permissions == "full" else []
    elif kind == "codex":
        args += ["-m", model] if model else []
        args += ["-c", f"model_reasoning_effort={effort}"] if effort else []
        if context == "long":
            catalog = os.environ.get(CODEX_CATALOG_ENV, "")
            if catalog:
                catalog_path = Path(catalog).expanduser()
                if catalog_path.is_file():
                    args += ["-c", f"model_catalog_json={catalog_path}"]
                else:
                    notes.append(f"codex: ${CODEX_CATALOG_ENV}={catalog} is not a file; ignored")
            args += ["-c", "model_context_window=1000000"]
        if permissions == "full":
            args += ["--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust"]
    elif kind == "claude":
        args += ["--model", model] if model else []
        args += ["--effort", effort] if effort else []
        if context == "long":
            notes.append("claude: context size follows the model (choose a 1M-context model); --context ignored")
        args += ["--dangerously-skip-permissions"] if permissions == "full" else []
    return args, notes


def cmd_spawn_worker(args: argparse.Namespace, client: HerdrClient) -> int:
    if args.machine:
        print("Error: spawn-worker does not support --machine", file=sys.stderr)
        return 2
    workspace = args.workspace or ("" if args.session else os.environ.get("HERDR_WORKSPACE_ID", ""))
    if not workspace:
        print("Error: --workspace is required outside a Herdr pane", file=sys.stderr)
        return 2
    cwd = str(Path(args.cwd).expanduser().resolve())
    agent_args, notes = build_agent_args(args.kind, args.model, args.effort, args.context, args.permissions)
    agent_args += shlex.split(args.agent_args)
    summary = (f"{args.name}: {args.kind} model={args.model or 'default'} effort={args.effort or 'default'} "
               f"context={args.context} permissions={args.permissions}")
    for note in notes:
        print(f"Note: {note}", file=sys.stderr)
    if args.dry_run:
        print(f"[dry-run] new tab '{args.name}' in {workspace} (cwd {cwd}): herdr agent start {args.name} "
              f"--kind {args.kind} -- {shlex.join(agent_args)}")
        return 0

    try:
        existing = client.get_agent(args.name)
    except HerdrError:
        existing = None
    if existing is not None:
        print(f"Worker {args.name} already exists in {existing.pane_id} ({existing.status}); not starting another")
        return 0

    pane_id = client.create_tab(workspace, cwd, args.name)
    try:
        client.start_agent(args.name, args.kind, pane_id, agent_args)
    except HerdrError as exc:
        if exc.code != "agent_not_ready":
            try:
                client.close_pane(pane_id)
            except HerdrError:
                pass
            raise
    ok, handled, detail = wait_until_agent_ready(
        client, args.name, args.start_timeout, auto_dialogs=not args.no_auto_dialogs, wait=time.sleep,
    )
    if not ok:
        print(f"Error: {args.name} is not ready; inspect `herdr agent read {args.name} --source visible`: {detail}",
              file=sys.stderr)
        return 4

    orch_dir = resolve_orch_dir(args)
    if orch_dir.is_dir():
        path = orch_dir / "workers.json"
        try:
            workers = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            workers = {}
        workers[args.name] = {"pane_id": pane_id, "kind": args.kind, "model": args.model, "effort": args.effort,
                              "context": args.context, "permissions": args.permissions, "cwd": cwd,
                              "created_at": time.time()}
        write_json_atomic(path, workers)
    extra = f" ({'; '.join(handled)})" if handled else ""
    print(f"Started worker {summary} in tab pane {pane_id}{extra}")
    return 0


def cmd_watch(args: argparse.Namespace, client: HerdrClient) -> int:
    orch_dir = resolve_orch_dir(args)
    state_path = orch_dir / "STATE.md"
    task_features = not args.machine or orch_dir.is_dir()
    log_path = None if args.no_log or (args.machine and not task_features) else Path(args.log_file or (orch_dir / "events.log"))
    workers = [w.strip() for w in args.workers.split(",") if w.strip()] if args.workers else None
    workspace = scope_from_args(args, workers)
    excludes = [value for value in (args.manager, args.notify) if value]
    if not workers and not args.include_self and not (args.session or args.machine) and os.environ.get("HERDR_PANE_ID"):
        excludes.append(os.environ["HERDR_PANE_ID"])
    watcher = OrchWatcher(
        client=client, orch_dir=orch_dir, workers=workers, workspace=workspace,
        exclude_targets=excludes, tail_lines=args.tail_lines, stall_sec=args.stall_sec,
        emit_initial_blocked=not args.no_initial_blocked,
        emit_initial_done=args.emit_initial_done, task_features=task_features,
    )

    stop_event = threading.Event()
    def handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    started = time.monotonic()
    deadline = started + args.timeout_sec if args.timeout_sec > 0 else None
    emitted_batches = 0
    once_actionable = False
    pending_notify: list[WatchEvent] = []
    pending_ack: dict[tuple[str, float | None], WatchEvent] = {}
    gate = NotifyGate()
    gate.input_guard.draft_idle_sec = getattr(args, "draft_idle_sec", DEFAULT_DRAFT_IDLE_SEC)
    gate.input_guard.recheck_delay = DEFAULT_INPUT_RECHECK_SEC
    gate.input_guard.wait = stop_event.wait
    last_notify_reason = ""
    last_clear_msg = ""
    wakeups_since_clear = 0
    if not args.quiet:
        scope = ",".join(workers) if workers else f"workspace={workspace or 'all'}"
        print(f"[orch-watch] watching ({scope}) every {args.interval}s | notify={args.notify or 'stdout-only'} | stall={args.stall_sec}s",
              file=sys.stderr, flush=True)

    while not stop_event.is_set():
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            if not args.quiet:
                print(f"[orch-watch] timeout after {args.timeout_sec}s", file=sys.stderr, flush=True)
            return 124

        events: list[WatchEvent] = []
        if not (args.max_events > 0 and emitted_batches >= args.max_events) and not (args.once and once_actionable):
            try:
                events = watcher.poll_once(now=now)
            except HerdrError as exc:
                print(f"[orch-watch] poll error: {exc}", file=sys.stderr, flush=True)
            if deadline is not None and time.monotonic() >= deadline:
                return 124

        if events:
            append_event_log(log_path, events)
            digest = format_event_digest(events, state_path)
            if args.json:
                print(json.dumps([event.to_dict() for event in events], ensure_ascii=False), flush=True)
            else:
                print(digest, flush=True)
            emitted_batches += 1
            once_actionable = once_actionable or any(
                event.kind in ("completed", "blocked", "stalled", "exited") for event in events
            )
            if args.notify:
                coalesce_events(pending_notify, events)
                for event in events:
                    if event.task_id:
                        pending_ack[(event.task_id, event.task_dispatched_at)] = event
            elif task_features:
                ack_task_events(orch_dir, events)

        if deadline is not None and time.monotonic() >= deadline:
            return 124
        clear_pending = False
        draft_idle_sec = getattr(args, "draft_idle_sec", DEFAULT_DRAFT_IDLE_SEC)
        if args.notify and task_features:
            clear_state, clear_msg = process_clear_request(
                client,
                orch_dir,
                stop_event.wait,
                input_guard=gate.input_guard,
                draft_idle_sec=draft_idle_sec,
            )
            if clear_msg and clear_msg != last_clear_msg and not args.quiet:
                print(f"[orch-watch] {clear_msg}", file=sys.stderr, flush=True)
            if clear_msg or clear_state == "none":
                last_clear_msg = clear_msg
            if clear_state == "done":
                wakeups_since_clear = 0
            clear_pending = clear_state in ("waiting", "error")
        if args.notify and pending_notify and not clear_pending:
            budget_hit = args.clear_after > 0 and wakeups_since_clear + 1 >= args.clear_after
            gate.hint = (
                f"Context budget ({wakeups_since_clear + 1} wakeups): update STATE.md, then run "
                f"`{shlex.join(cli_parts() + ['request-clear', '--orch-dir', str(orch_dir), '--manager', args.notify])}` LAST."
            ) if budget_hit else ""
            delivered, reason = try_notify_manager(client, args.notify, pending_notify, state_path, gate)
            if reason and reason != last_notify_reason and not args.quiet:
                print(f"[orch-watch] notify {args.notify}: {reason}", file=sys.stderr, flush=True)
            if reason:
                last_notify_reason = reason
            if delivered:
                wakeups_since_clear += 1
                confirmed = list(gate.confirmed_events)
                if task_features:
                    ack_task_events(orch_dir, confirmed)
                for event in confirmed:
                    if event.task_id:
                        pending_ack.pop((event.task_id, event.task_dispatched_at), None)
                gate.confirmed_events.clear()
        if (
            args.notify
            and gate.input_guard.stashed_draft is not None
            and gate.delivery_ts is None
            and not pending_notify
            and not clear_pending
        ):
            _restored, restore_msg = try_restore_stashed_draft(
                client,
                gate.input_guard,
                recheck_delay=DEFAULT_INPUT_RECHECK_SEC,
                wait=stop_event.wait,
            )
            if restore_msg and not args.quiet:
                print(f"[orch-watch] {restore_msg}", file=sys.stderr, flush=True)
        if args.once and once_actionable and not pending_notify:
            return 0
        if args.max_events > 0 and emitted_batches >= args.max_events and not pending_notify:
            return 0
        if deadline is not None and time.monotonic() >= deadline:
            return 124

        # Confirm a just-submitted notification quickly instead of waiting a full interval.
        sleep_sec = min(0.5, max(0.2, args.interval)) if gate.delivery_ts is not None else max(0.2, args.interval)
        if deadline is not None:
            sleep_sec = min(sleep_sec, max(0.0, deadline - time.monotonic()))
        if sleep_sec:
            stop_event.wait(sleep_sec)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="herdr-orch-watch",
        description="Zero-token Herdr multi-pane orchestration watcher and helper.",
    )
    target_group = p.add_mutually_exclusive_group()
    target_group.add_argument("--session", help="Target a named Herdr session (`herdr --session <name>`).")
    target_group.add_argument("--machine", help="Target a saved Herdr SSH machine (`herdr --machine <label>`).")
    p.add_argument("--herdr-bin", default="herdr", help="Path to herdr binary (default: herdr).")

    sub = p.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize `.orch/STATE.md` and `.orch/reports/`.")
    p_init.add_argument("--orch-dir", default=".orch", help="Orchestration directory (default: .orch).")
    p_init.add_argument("--goal", default="", help="One-line goal to place in STATE.md.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing STATE.md.")

    # status
    p_status = sub.add_parser("status", help="Show compact 1-line-per-worker status summary.")
    p_status.add_argument("--orch-dir", default=".orch", help="Orchestration directory (default: .orch).")
    p_status.add_argument("--workers", default="", help="Comma-separated worker names or pane IDs.")
    p_status.add_argument("--workspace", default="", help="Filter by workspace ID (defaults to $HERDR_WORKSPACE_ID).")
    p_status.add_argument("--all-workspaces", action="store_true", help="Include agents across all workspaces.")
    p_status.add_argument("--manager", default="", help="Manager agent name or pane ID to exclude.")
    p_status.add_argument("--include-self", action="store_true", help="Include the current $HERDR_PANE_ID.")
    p_status.add_argument("--tail-lines", type=int, default=30, help="Lines to inspect for markers (default: 30).")
    p_status.add_argument("--with-markers", action="store_true", help="Read markers even for working agents.")
    p_status.add_argument("--json", action="store_true", help="Output JSON.")

    # dispatch
    p_disp = sub.add_parser("dispatch", help="Send a prompt to a worker with the mandatory report handoff suffix.")
    p_disp.add_argument("worker", help="Target worker name or pane ID.")
    p_disp.add_argument("--task", required=True, help="Task ID (e.g. T-01).")
    p_disp.add_argument("--prompt", default="", help="Task prompt text.")
    p_disp.add_argument("--prompt-file", default="", help="Read task prompt text from file.")
    p_disp.add_argument("--orch-dir", default=".orch", help="Orchestration directory (default: .orch).")
    p_disp.add_argument("--dry-run", action="store_true", help="Print full prompt without sending.")
    p_disp.add_argument("--force", action="store_true", help="Prompt even when target is not idle/done.")
    p_disp.add_argument("--review-gate", default="", help="Registered task.<id> or batch.<id> review gate.")
    p_disp.add_argument("--review-role", choices=("blocking", "advisory", "fix"), help="Gated assignment role.")

    p_review = sub.add_parser("review", help="Bind reviewers and manage bounded review gates.")
    p_review.add_argument("--orch-dir", default=".orch")
    actions = p_review.add_subparsers(dest="review_action", required=True)
    bind, open_gate, list_gates, record = (actions.add_parser(action) for action in ("bind", "open", "list", "record"))
    for action in (bind, open_gate, list_gates, record):
        action.add_argument("--orch-dir", default=argparse.SUPPRESS)
    bind.add_argument("pane")
    open_gate.add_argument("gate")
    open_gate.add_argument("--reviewer", required=True)
    open_gate.add_argument("--advisory", default="")
    open_gate.add_argument("--members", required=True)
    open_gate.add_argument("--sha", required=True)
    open_gate.add_argument("--cap", type=int, choices=REVIEW_CAPS, default=3, help="Blocking round ceiling (default: 3).")
    list_gates.add_argument("--gate")
    record.add_argument("gate")
    record.add_argument("--task", required=True)
    record.add_argument("--result", required=True, choices=("pass", "fail", "verified", "unavailable", "critical"))
    for flag in ("--open-ids", "--fixed-ids", "--critical-ids", "--sha"):
        record.add_argument(flag, default="")

    # resume
    p_res = sub.add_parser("resume", help="Send the minimal stateless resume prompt to a cleared Manager pane.")
    p_res.add_argument("manager", help="Target Manager agent name or pane ID.")
    p_res.add_argument("--orch-dir", default=".orch", help="Orchestration directory (default: .orch).")
    p_res.add_argument("--extra", default="", help="Optional short extra instruction.")
    p_res.add_argument("--dry-run", action="store_true", help="Print resume prompt without sending.")
    p_res.add_argument("--force", action="store_true", help="Prompt even when target is not idle/done.")

    # watch
    p_watch = sub.add_parser("watch", help="Watch worker panes at 0 LLM tokens and emit compact wakeup digests.")
    p_watch.add_argument("--orch-dir", default=".orch", help="Orchestration directory (default: .orch).")
    p_watch.add_argument("--workers", default="", help="Comma-separated worker names or pane IDs.")
    p_watch.add_argument("--workspace", default="", help="Filter by workspace ID (defaults to $HERDR_WORKSPACE_ID).")
    p_watch.add_argument("--all-workspaces", action="store_true", help="Watch agents across all workspaces.")
    p_watch.add_argument("--manager", default="", help="Manager agent name or pane ID to exclude from workers.")
    p_watch.add_argument("--notify", default="", help="Wake this Manager agent via `herdr agent prompt` when idle/done.")
    p_watch.add_argument("--include-self", action="store_true", help="Do not auto-exclude $HERDR_PANE_ID.")
    p_watch.add_argument("--interval", type=float, default=3.0, help="Polling interval in seconds (default: 3.0).")
    p_watch.add_argument("--tail-lines", type=int, default=30, help="Lines to read on event / progress probe (default: 30).")
    p_watch.add_argument("--stall-sec", type=float, default=600.0, help="Seconds a working agent's terminal output may stay unchanged before stall alert (0 disables).")
    p_watch.add_argument("--once", action="store_true", help="Exit after the first event batch (and notification if --notify set).")
    p_watch.add_argument("--timeout-sec", type=float, default=0.0, help="Optional timeout in seconds (exits 124 on timeout).")
    p_watch.add_argument("--max-events", type=int, default=0, help="Stop after N event batches (0 = unlimited).")
    p_watch.add_argument("--no-initial-blocked", action="store_true", help="Do not alert immediately on already-blocked workers.")
    p_watch.add_argument("--emit-initial-done", action="store_true", help="Emit immediately for workers already in `done` state at startup.")
    p_watch.add_argument("--log-file", default="", help="Event log path (default: <orch-dir>/events.log).")
    p_watch.add_argument("--no-log", action="store_true", help="Disable writing events.log.")
    p_watch.add_argument("--json", action="store_true", help="Print events as JSON lines on stdout.")
    p_watch.add_argument("--quiet", action="store_true", help="Suppress stderr status messages.")
    p_watch.add_argument("--clear-after", type=int, default=8,
                         help="After N delivered wakeups since the last /clear, ask the Manager to request-clear (0 disables; default 8).")
    p_watch.add_argument("--draft-idle-sec", type=float, default=DEFAULT_DRAFT_IDLE_SEC,
                         help="Seconds an unchanged non-empty Manager input draft waits before being stashed to .orch/drafts/, cleared, and restored when idle (0 disables auto-stash; default 300).")

    # request-clear
    p_rc = sub.add_parser(
        "request-clear",
        help="Manager asks the watcher to /clear it (or --relaunch-only) and send the resume prompt once its turn ends.",
    )
    p_rc.add_argument("--manager", default="", help="Manager agent name or pane ID (default: $HERDR_PANE_ID).")
    p_rc.add_argument("--orch-dir", default=".orch", help="Orchestration directory (default: .orch).")
    p_rc.add_argument("--reason", default="", help="Optional short reason, recorded in the request.")
    p_rc.add_argument("--model", default="", help="Desired model ID (defaults to STATE.md Panes row if set).")
    p_rc.add_argument("--effort", default="", help="Desired reasoning effort (defaults to STATE.md Panes row if set).")
    p_rc.add_argument("--context", choices=("", "default", "long"), default="",
                      help="Desired context tier (defaults to STATE.md Panes row if set).")
    p_rc.add_argument("--relaunch-only", action="store_true",
                      help="Relaunch the CLI in-place with updated --model/--context without clearing conversation.")
    p_rc.add_argument("--resume-session", default="",
                      help="Session ID to pass via --resume when using --relaunch-only.")

    # spawn-worker
    p_sw = sub.add_parser(
        "spawn-worker",
        help="Create a worker agent in its own background tab with explicit model / effort / context / permissions.",
    )
    p_sw.add_argument("name", help="Unique worker agent name (also the tab label).")
    p_sw.add_argument("--kind", required=True, choices=("copilot", "codex", "claude"), help="Agent CLI to start.")
    p_sw.add_argument("--model", default="", help="Model ID (agent default if omitted).")
    p_sw.add_argument("--effort", default="high", help="Reasoning effort, e.g. low|medium|high|xhigh|max (default: high; '' = agent default).")
    p_sw.add_argument("--context", choices=("default", "long"), default="long", help="Context window: long = ~1M where supported (default: long).")
    p_sw.add_argument("--permissions", choices=("full", "ask"), default="full",
                      help="full = no approval prompts (default); ask = agent asks, so the worker will BLOCK on tool use.")
    p_sw.add_argument("--cwd", default=".", help="Working directory for the worker (default: current directory).")
    p_sw.add_argument("--workspace", default="", help="Workspace ID (default: $HERDR_WORKSPACE_ID).")
    p_sw.add_argument("--orch-dir", default=".orch", help="Orchestration directory for workers.json (default: .orch).")
    p_sw.add_argument("--start-timeout", type=float, default=90.0, help="Seconds to wait until the agent is ready (default: 90).")
    p_sw.add_argument("--no-auto-dialogs", action="store_true", help="Do not answer known startup dialogs (folder trust, update prompt).")
    p_sw.add_argument("--dry-run", action="store_true", help="Print the planned tab and agent command only.")
    p_sw.add_argument("--agent-args", default="", help="Extra native agent args as one shell-quoted string.")

    # ensure-watcher
    p_ens = sub.add_parser(
        "ensure-watcher",
        help="Idempotently start the watcher daemon in its own background tab (no-op if already running).",
    )
    p_ens.add_argument("--manager", default="", help="Manager agent name or pane ID to notify (default: $HERDR_PANE_ID).")
    p_ens.add_argument("--orch-dir", default=".orch", help="Orchestration directory (default: .orch).")
    p_ens.add_argument("--start-timeout", type=float, default=10.0, help="Seconds to wait for the watcher to start (default: 10).")
    p_ens.add_argument("--restart", action="store_true", help="Stop an already-running watcher and restart it in the same tab.")
    p_ens.add_argument("--dry-run", action="store_true", help="Print the planned action without changing panes.")
    p_ens.add_argument("watch_args", nargs=argparse.REMAINDER, help="Extra `watch` options after `--` (e.g. -- --stall-sec 900).")

    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "init":
        return cmd_init(args)

    client = HerdrClient(
        binary=args.herdr_bin,
        session=args.session,
        machine=args.machine,
    )

    try:
        if args.command == "status":
            return cmd_status(args, client)
        if args.command == "dispatch":
            return cmd_dispatch(args, client)
        if args.command == "review":
            return cmd_review(args, client)
        if args.command == "resume":
            return cmd_resume(args, client)
        if args.command == "watch":
            return cmd_watch(args, client)
        if args.command == "ensure-watcher":
            return cmd_ensure_watcher(args, client)
        if args.command == "request-clear":
            return cmd_request_clear(args, client)
        if args.command == "spawn-worker":
            return cmd_spawn_worker(args, client)
    except HerdrError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.returncode or 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
