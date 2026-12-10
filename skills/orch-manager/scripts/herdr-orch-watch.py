#!/usr/bin/env python3
"""Zero-token Herdr multi-pane orchestration helper & watcher.

Monitors worker agent panes via `herdr` CLI JSON API (0 LLM tokens while waiting),
detects completion / blocked / stall / report-update transitions, and prints or
delivers a compact event digest to a stateless Manager pane backed by `.orch/STATE.md`.
"""

from __future__ import annotations

import argparse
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

## Active Decisions & Constraints
- Keep `.orch/STATE.md` under 100 lines; store detailed task output in `.orch/reports/<task_id>.md`.
- Workers write <= 30-line reports and end with `DONE <task_id>` or `BLOCKED <task_id>: <reason>`.

## Next Action
1. Fill in the Pane table and Task Board, start the watcher, then dispatch T-01 via `<CLI> dispatch`.
"""

WORKER_HANDOFF_SUFFIX = """---
[Handoff Protocol — Mandatory]
1. When finished or blocked, write a concise report (MAX 30 lines) to `<REPORT_PATH>` containing:
   - Status (`DONE` or `BLOCKED`), branch & commit hash (if any)
   - Summary (1-3 bullets)
   - Changed files
   - Verification commands run and PASS/FAIL result
   - Remaining risks or questions (if any)
2. End your FINAL ASSISTANT MESSAGE (not a shell command or tool output) with a standalone last line: write `DONE <TASK_ID>` on success, or `BLOCKED <TASK_ID>: <reason>` if blocked.
3. Keep terminal output concise so the Manager does not need to read full scrollback."""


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

    def read_agent(self, target: str, lines: int = 30, source: str = "recent-unwrapped") -> str:
        # `herdr agent read` prints raw terminal text (not JSON); accept a JSON envelope too.
        args = ["agent", "read", target, "--source", source]
        if source != "visible":
            args.extend(["--lines", str(lines)])
        try:
            raw = self._run_text(args)
        except HerdrError as exc:
            if source != "visible" and exc.code == "agent_not_idle":
                return self.read_agent(target, source="visible")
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
    """Return the last few non-empty, non-chrome lines truncated for low token cost."""
    meaningful: list[str] = []
    for line in reversed(normalize_pane_text(text, status)):
        cleaned = line.strip()
        if not cleaned or _RULE_RE.fullmatch(cleaned):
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


def format_event_digest(events: Sequence[WatchEvent], state_path: Path) -> str:
    """Format at most ten event lines for a Manager wakeup."""
    lines = [f"[orch-watch] {len(events)} event(s) — state: {state_path.as_posix()}"]
    for ev in events[:10]:
        parts = [f"- {ev.kind.upper()} {ev.target} ({ev.pane_id})"]
        if ev.prev_status and ev.prev_status != ev.status:
            parts.append(f"{ev.prev_status}->{ev.status}")
        else:
            parts.append(ev.status)
        if ev.marker:
            marker_txt = f"{ev.marker.kind} {ev.marker.task_id}"
            if ev.marker.detail:
                marker_txt += f": {ev.marker.detail[:80]}"
            parts.append(f"marker=[{marker_txt}]")
        if ev.report:
            rep = f"report={ev.report.path.as_posix()} ({ev.report.lines}L)"
            if ev.report.headline:
                rep += f" '{ev.report.headline[:70]}'"
            parts.append(rep)
        if ev.note:
            parts.append(ev.note)
        if ev.kind in ("blocked", "stalled") and ev.tail_excerpt:
            parts.append("tail: " + " // ".join(ev.tail_excerpt[-2:]))
        lines.append(" | ".join(parts))
    if len(events) > 10:
        lines.append(f"… +{len(events) - 10} more (see events.log)")
    lines.append(
        f"Next: inspect listed report(s) only, update {state_path.as_posix()}, and advance Next Action."
    )
    return "\n".join(lines)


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


def try_notify_manager(
    client: HerdrClient,
    manager_target: str,
    pending_events: list[WatchEvent],
    state_path: Path,
    gate: NotifyGate | None = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """Submit once, then confirm Manager activity before reporting delivery."""
    if not pending_events:
        return False, "empty"
    gate = gate or NotifyGate()
    ts = time.monotonic() if now is None else now
    if gate.delivery_ts is None and gate.error_seq is None and ts < gate.next_retry_ts:
        return False, "notification backoff"
    try:
        mgr = client.get_agent(manager_target)
    except HerdrError as exc:
        if ts >= gate.next_retry_ts:
            gate.next_retry_ts = ts + gate.backoff_sec
            gate.backoff_sec = min(60.0, gate.backoff_sec * 2)
        return False, f"manager lookup failed: {exc}"

    if gate.delivery_ts is not None:
        if mgr.state_change_seq == gate.state_change_seq:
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
    if mgr.status not in ("idle", "done"):
        return False, f"manager is {mgr.status}; queued {len(pending_events)} event(s)"

    digest = format_event_digest(pending_events, state_path)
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

    full_prompt = build_worker_prompt(prompt_text, args.task, reports_dir)
    if args.dry_run:
        print(f"[dry-run] target={args.worker} task={args.task}")
        print(full_prompt)
        return 0

    agent = ready_target(client, args.worker, args.force)
    if not args.machine:
        reports_dir.mkdir(parents=True, exist_ok=True)
    dispatched_at = time.time()
    report_path = reports_dir / f"{args.task}.md"
    previous_entries: dict[str, dict[str, Any] | None] = {}
    if local_tasks:
        def record(tasks: dict[str, dict[str, Any]]) -> None:
            nonlocal dispatched_at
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
        client.prompt_agent(args.worker, full_prompt, verify=True)
    except HerdrError as exc:
        if local_tasks:
            def rollback(tasks: dict[str, dict[str, Any]]) -> None:
                current = tasks.get(args.task)
                if current and current.get("dispatched_at") == dispatched_at:
                    for task_id, old in previous_entries.items():
                        if old is None:
                            tasks.pop(task_id, None)
                        elif task_id == args.task or tasks.get(task_id, {}).get("state") == "superseded":
                            tasks[task_id] = old
            mutate_tasks(orch_dir, rollback)
        if exc.code in ("agent_prompt_stalled", "timeout"):
            print(f"Error: {exc}", file=sys.stderr)
            return 4
        if exc.code == "agent_blocked":
            print(f"Error: {args.worker} is blocked; inspect with herdr agent read --source visible", file=sys.stderr)
            return 3
        raise
    print(f"Dispatched {args.task} -> {args.worker} (report: {(reports_dir / (args.task + '.md')).as_posix()})")
    return 0


def cmd_resume(args: argparse.Namespace, client: HerdrClient) -> int:
    orch_dir = resolve_orch_dir(args)
    state_path = orch_dir / "STATE.md"
    if not state_path.exists():
        print(f"Warning: {state_path} does not exist yet.", file=sys.stderr)
    status_parts = [resolve_cli_command()]
    if args.session:
        status_parts += ["--session", args.session]
    status_parts += ["status", "--orch-dir", str(orch_dir), "--manager", args.manager]
    cli = shlex.join(status_parts)
    msg = (
        f"读取 `{state_path.as_posix()}`，先核对 watcher pane 是否仍在运行以免重复启动，运行 `{cli}` 核对各 worker 状态，"
        f"如有新完成任务仅读取对应 `{orch_dir.as_posix()}/reports/<task_id>.md`，"
        f"更新 `{state_path.as_posix()}` 并按 Next Action 继续推进。"
    )
    if args.extra:
        msg += f"\n补充说明：{args.extra.strip()}"

    if args.dry_run:
        print(f"[dry-run] target={args.manager}")
        print(msg)
        return 0

    ready_target(client, args.manager, args.force)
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
    last_notify_reason = ""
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
        if args.notify and pending_notify:
            delivered, reason = try_notify_manager(client, args.notify, pending_notify, state_path, gate)
            if reason and reason != last_notify_reason and not args.quiet:
                print(f"[orch-watch] notify {args.notify}: {reason}", file=sys.stderr, flush=True)
            if reason:
                last_notify_reason = reason
            if delivered:
                confirmed = list(gate.confirmed_events)
                if task_features:
                    ack_task_events(orch_dir, confirmed)
                for event in confirmed:
                    if event.task_id:
                        pending_ack.pop((event.task_id, event.task_dispatched_at), None)
                gate.confirmed_events.clear()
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
        if args.command == "resume":
            return cmd_resume(args, client)
        if args.command == "watch":
            return cmd_watch(args, client)
    except HerdrError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return exc.returncode or 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
