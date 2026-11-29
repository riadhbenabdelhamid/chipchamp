"""Multi-agent orchestration (SPEC §8.10).

Deterministic fan-out of typed subagents with the orchestrator owning synthesis:

- **FR-MA-01** — each subagent gets a least-privilege tool subset from its Role.
- **FR-MA-02** — all subagents share the parent's JobRunner (one job store, one
  license-token pool, one budget ledger), so a 40-wide fan-out cannot consume 40
  licensed seats: licensed jobs queue on the shared semaphores. A `max_concurrent`
  cap bounds model-call parallelism as well.
- **FR-MA-03** — only the orchestrator can report success: subagent tool sets
  exclude ``report.done``/``evidence.bundle`` structurally, and subagent job
  records + edits are merged back into the parent context, where the parent's
  gate validation runs.

Nothing a subagent works out is thrown away. Each one's transcript is saved as
it runs and its full report is written to a file under
``.chipchamp/subagents/<run>/``; the parent gets the path along with the text.
A subagent that stops short of an answer still writes one (see
``AgentLoop(final_report=True)``).
"""
from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable, Optional

from ..tools.context import ToolContext
from .loop import AgentLoop
from .roles import builtin_roles
from .session import Session


@dataclass
class SubagentTask:
    role: str
    prompt: str
    label: str = ""


@dataclass
class SubagentResult:
    label: str
    role: str
    text: str
    steps: int = 0
    jobs: list[str] = field(default_factory=list)
    edited: list[str] = field(default_factory=list)
    error: Optional[str] = None
    stopped: str = ""        # "" finished | step_limit | budget | error | crashed
    report: str = ""         # workspace-relative path of the full report
    transcript: str = ""     # … and of the saved conversation


class Orchestrator:
    def __init__(self, ctx: ToolContext, gateway_factory: Callable[[str], object],
                 max_concurrent: int = 4, max_steps_cap: Optional[int] = None,
                 on_event: Optional[Callable[[str, dict], None]] = None):
        """`gateway_factory(role_name)` returns a gateway per subagent — this is
        where model routing (§14) plugs in (e.g. small model for wave-analysts).

        Steps per subagent come from config (``[agent.subagent_steps]``), and
        are unlimited when it says nothing. `max_steps_cap` is for a caller
        that wants a ceiling of its own on top; None adds none."""
        self.ctx = ctx
        self.gateway_factory = gateway_factory
        self.max_concurrent = max(1, max_concurrent)
        self.max_steps_cap = max_steps_cap
        self.roles = builtin_roles()
        self.on_event = on_event or (lambda k, d: None)
        self.run_dir = ""        # where this fan-out's reports land

    def _child_context(self) -> ToolContext:
        # share runner (job store + license pool) and policy (ledger + ACL)
        return ToolContext(self.ctx.ws, target=self.ctx.target_name,
                           runner=self.ctx.runner, policy=self.ctx.policy)

    def _steps_for(self, role) -> Optional[int]:
        steps = role.max_steps
        configured = getattr(self.ctx.ws, "subagent_max_steps", None)
        if callable(configured):
            steps = configured(role.name, role.max_steps)
        if self.max_steps_cap is not None:
            steps = self.max_steps_cap if steps is None else min(steps, self.max_steps_cap)
        return steps

    def _store(self) -> str:
        """The directory for this fan-out's reports and transcripts, made on
        first use. Empty when it cannot be made: saving is a courtesy to the
        human and the parent, never a reason to fail the fan-out."""
        if not self.run_dir:
            try:
                from ..util.ids import new_session_id
                d = self.ctx.ws.dot / "subagents" / new_session_id()
                d.mkdir(parents=True, exist_ok=True)
                self.run_dir = str(d)
            except Exception:
                self.run_dir = ""
        return self.run_dir

    def _run_one(self, task: SubagentTask, index: int = 0) -> SubagentResult:
        role = self.roles.get(task.role)
        if role is None:
            return SubagentResult(label=task.label, role=task.role, text="",
                                  error=f"unknown role '{task.role}'",
                                  stopped="error")
        child = self._child_context()
        gateway = self.gateway_factory(role.name)
        # Its own model's window, not the parent's: routing may give a role a
        # different model. Without a transcript budget a subagent grew until
        # the server's slot overflowed — and with no step limit it would.
        try:
            from ..limits import limits_for
            child.limits = limits_for(gateway, self.ctx.ws.config)
        except Exception:
            pass
        role_tools = role.tools()
        guards = self.ctx.ws.guards(headless=True).as_kwargs()
        if "report.done" not in role_tools:
            guards["require_report_done"] = False   # cannot demand a tool it lacks
        store = self._store()
        name = f"{index + 1:02d}-" + (re.sub(r"[^A-Za-z0-9_.-]+", "-",
                                             task.label or role.name)[:40] or role.name)
        session = Session(name, store, target=self.ctx.target_name) if store else None
        loop = AgentLoop(
            child, gateway, session=session,
            max_steps=self._steps_for(role),
            tools=role_tools, system_suffix=role.system_suffix,
            on_event=lambda k, d, _l=task.label: self.on_event(k, {**d, "subagent": _l}),
            context_budget=getattr(child.limits, "transcript_chars", 0),
            final_report=True,
            **guards)
        try:
            out = loop.run(task.prompt)
        except Exception as e:  # a crashed subagent must not kill the fan-out
            res = SubagentResult(label=task.label, role=role.name, text="",
                                 error=f"{type(e).__name__}: {e}", stopped="crashed")
            self._save(res, name, session)
            return res
        # merge evidence back into the parent (FR-MA-03: parent owns gates)
        self.ctx.task_jobs.extend(child.task_jobs)
        for path, e in child.edits.items():
            base = self.ctx.edits.get(path)
            self.ctx.record_edit(path, base["old"] if base else e["old"],
                                 e["new"], e["status"])
        failed = bool(out.get("error"))
        text = out.get("text", "")
        if failed:
            # the model call itself failed, so there is no report — but what
            # the subagent had worked out by then is kept, not discarded
            notes = out.get("notes") or ""
            text = ("(no final report: " + str(out.get("text", "")).strip() + ". "
                    + ("Notes it made along the way:)\n" + notes if notes
                       else "It left no notes.)"))
        res = SubagentResult(
            label=task.label, role=role.name, text=text,
            steps=out.get("steps", 0), jobs=out.get("jobs", []),
            edited=sorted(child.edits),
            error=out.get("text") if failed else None,
            stopped=("error" if failed else "step_limit" if out.get("step_limit")
                     else "budget" if out.get("budget_stop") else ""))
        self._save(res, name, session)
        return res

    def _save(self, res: SubagentResult, name: str, session) -> None:
        """Write the full report next to the transcript and record both paths."""
        if not self.run_dir:
            return
        try:
            if session is not None:
                session.save()
                res.transcript = self.ctx.rel(os.path.join(self.run_dir, name + ".json"))
            how = {"": "finished", "step_limit": "stopped at its step limit",
                   "budget": "stopped at the model-token budget",
                   "error": "stopped on an error", "crashed": "crashed"}[res.stopped]
            head = [f"# {res.label or res.role}", "",
                    f"- role: {res.role}", f"- steps: {res.steps}", f"- outcome: {how}"]
            if res.error:
                head.append(f"- error: {res.error}")
            if res.jobs:
                head.append(f"- jobs: {', '.join(res.jobs)}")
            if res.edited:
                head.append(f"- edited: {', '.join(res.edited)}")
            if res.transcript:
                head.append(f"- transcript: {res.transcript}")
            path = os.path.join(self.run_dir, name + ".md")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(head) + "\n\n" + (res.text or "(no text)") + "\n")
            res.report = self.ctx.rel(path)
        except Exception:
            pass

    def run(self, tasks: list[SubagentTask]) -> list[SubagentResult]:
        if not tasks:
            return []
        self.run_dir = ""            # one directory per fan-out
        self._store()
        results: list[Optional[SubagentResult]] = [None] * len(tasks)
        with ThreadPoolExecutor(max_workers=min(self.max_concurrent, len(tasks))) as pool:
            futs = {pool.submit(self._run_one, t, i): i for i, t in enumerate(tasks)}
            for fut in as_completed(futs):
                i = futs[fut]
                try:
                    results[i] = fut.result()
                except Exception as e:
                    results[i] = SubagentResult(label=tasks[i].label,
                                                role=tasks[i].role, text="",
                                                error=f"{type(e).__name__}: {e}",
                                                stopped="crashed")
        return [r for r in results if r is not None]
