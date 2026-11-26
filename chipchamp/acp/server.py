"""ACP agent server: the Chipchamp agent loop behind the Agent Client Protocol.

    chipchamp acp            (an editor starts this and talks to it on stdio)

Three kinds of work, three threads:

  * the READER (wire.Peer) routes every incoming line. `session/cancel` is
    handled right there, so it is never stuck behind the turn it cancels;
  * the CONTROL thread answers everything that is quick — initialize, opening
    and listing sessions, changing mode — so a second conversation can be
    opened while a first one is working;
  * the thread that called `serve()` runs the prompt turns, one at a time.

Turns run on the serving thread on purpose. Cancelling a turn must stop a
model call or a half-hour simulation NOW, and the one mechanism the agent
loop, the job runner and the tools are already built and tested against is
the Ctrl-C path: an interrupt answers the open tool calls, kills the job's
process tree and leaves a transcript that can be resumed. So a cancel is
delivered as exactly that — an interrupt of the serving thread.
"""
from __future__ import annotations

import datetime
import os
import queue
import re
import signal
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

from . import translate as tr
from .wire import (INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST,
                   METHOD_NOT_FOUND, NOT_FOUND, Peer, RequestAborted, RpcError)

PROTOCOL_VERSION = 1

_COMMANDS = {
    "undo": ("revert the files the last task changed", None),
    "clear": ("reset the conversation", None),
    "skill": ("list the skill playbooks, or load one", "skill name, then the task"),
}
_DIFF_TOOLS = ("fs.write", "fs.edit")


def claim_stdio():
    """Take stdin/stdout for the protocol and point the process's own fd 0/1
    away from them. One stray `print`, one tool that reads stdin, one child
    process inheriting the pipe, and the editor is parsing garbage — so after
    this, everything that is not a protocol message lands on stderr and any
    read of stdin sees end-of-file."""
    sys.stdout.flush()
    rfile = os.fdopen(os.dup(0), "rb")
    wfile = os.fdopen(os.dup(1), "wb")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.dup2(2, 1)
    sys.stdin = open(os.devnull)
    sys.stdout = sys.stderr
    return rfile, wfile


class _Sess:
    """One open conversation: its workspace context, loop and editor state."""

    def __init__(self, sid, ctx, loop, session, mode, clients, has_model, reason):
        self.id, self.ctx, self.loop, self.session = sid, ctx, loop, session
        self.mode, self.clients = mode, clients
        self.has_model, self.reason = has_model, reason
        self.always_allow: set[str] = set()   # tools the human said "always" to
        self.staged: list[str] = []           # skill playbooks for the next task
        self.calls: dict[str, list[dict]] = {}  # open tool calls per (sub)agent
        self.streamed = False      # this model call's text already went out live
        self.after_text = False    # the last thing sent was message text
        self.usage = [0, 0]        # input / output tokens of the running turn
        self.task_text = ""        # what the running turn handed to the loop
        self.inputs_before = 0     # user requests on record when it started
        self.close_after_turn = False

    def close(self) -> None:
        for mc in self.clients or []:
            try:
                mc.close()
            except Exception:
                pass
        self.clients = []


class _Turn:
    def __init__(self, sess: _Sess):
        self.sess = sess
        self.thread = threading.current_thread()
        self.cancelled = False


class AcpServer:
    def __init__(self, root: Optional[str] = None, target: Optional[str] = None, *,
                 model: Optional[str] = None, provider: Optional[str] = None,
                 max_steps: int = 40,
                 gateway_factory: Optional[Callable] = None,
                 log: Optional[Callable[[str], None]] = None):
        """`root` pins the working repo for every session; left None, each
        session works in the project that contains the directory the editor
        names. `gateway_factory(ctx)` replaces model resolution (tests)."""
        self.root = str(Path(root).resolve()) if root else None
        self.target = target
        self.model, self.provider, self.max_steps = model, provider, max_steps
        self.gateway_factory = gateway_factory
        self.log = log or (lambda m: print(m, file=sys.stderr, flush=True))
        self.sessions: dict[str, _Sess] = {}
        self.client_caps: dict = {}
        self.peer: Optional[Peer] = None
        self._lock = threading.RLock()
        self._initialized = False
        self._prompts: queue.Queue = queue.Queue()
        self._control: queue.Queue = queue.Queue()
        self._queued: dict = {}            # prompt request id -> session id, not started
        self._cancelled_ids: set = set()   # queued prompts cancelled before they ran
        self._turn: Optional[_Turn] = None
        self._in_turn = False
        self._main_ident: Optional[int] = None
        self._cancel_signal = False
        self._call_seq = 0

    # ---- serving ---------------------------------------------------------------

    def serve(self, rfile=None, wfile=None) -> None:
        if rfile is None or wfile is None:
            rfile, wfile = claim_stdio()
        self.peer = Peer(rfile, wfile, log=self.log)
        on_main = threading.current_thread() is threading.main_thread()
        previous = None
        if on_main:
            self._main_ident = threading.get_ident()
            previous = signal.signal(signal.SIGINT, self._on_sigint)
        control = threading.Thread(target=self._control_loop, daemon=True,
                                   name="acp-control")
        control.start()
        self.peer.start(self._route)
        self.log(f"chipchamp acp: serving protocol v{PROTOCOL_VERSION} on stdio")
        try:
            while True:
                msg = self._prompts.get()
                if msg is None:
                    break
                self._run_prompt(msg)
        except KeyboardInterrupt:
            pass
        finally:
            self._control.put(None)
            for s in list(self.sessions.values()):
                s.close()
            self.peer.close()
            if on_main:
                signal.signal(signal.SIGINT, previous)

    def _route(self, msg: Optional[dict]) -> None:
        """Reader thread. Decide who handles a message; never block here."""
        if msg is None:                       # end of input: the editor is gone
            self._cancel_everything()
            self._prompts.put(None)
            return
        method, params = msg.get("method"), msg.get("params")
        params = params if isinstance(params, dict) else {}
        if method == "session/cancel":
            self._cancel(str(params.get("sessionId", "")))
        elif method == "session/prompt" and "id" in msg:
            with self._lock:
                self._queued[msg["id"]] = str(params.get("sessionId", ""))
            self._prompts.put(msg)
        else:
            self._control.put(msg)

    def _control_loop(self) -> None:
        while True:
            msg = self._control.get()
            if msg is None:
                return
            self._dispatch(msg)

    def _dispatch(self, msg: dict) -> None:
        if "id" not in msg:
            return                            # a notification we have no use for
        method, msg_id = msg.get("method"), msg["id"]
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        after = None
        try:
            if method == "initialize":
                result = self._initialize(params)
            elif not self._initialized:
                raise RpcError(INVALID_REQUEST, "send `initialize` first")
            elif method in self._METHODS:
                result = self._METHODS[method](self, params)
            else:
                raise RpcError(METHOD_NOT_FOUND, f"method not found: {method}")
            if isinstance(result, tuple):
                result, after = result
        except RpcError as e:
            self.peer.fail(msg_id, e.code, e.message, e.data)
            return
        except Exception as e:                # a broken workspace must not end the server
            self.log(f"chipchamp acp: {method} failed: {type(e).__name__}: {e}")
            self.peer.fail(msg_id, INTERNAL_ERROR, f"{type(e).__name__}: {e}")
            return
        self.peer.respond(msg_id, result)
        if after is not None:
            after()

    # ---- connection ------------------------------------------------------------

    def _initialize(self, params: dict) -> dict:
        from .. import __version__
        from .. import brand
        caps = params.get("clientCapabilities")
        self.client_caps = caps if isinstance(caps, dict) else {}
        self._initialized = True
        return {
            # a single integer; we speak exactly one, so that is the answer
            # whatever the editor proposed — it disconnects if it cannot
            "protocolVersion": PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": False, "audio": False,
                                       "embeddedContext": True},
                "mcpCapabilities": {"http": False, "sse": False},
                "sessionCapabilities": {"list": {}, "resume": {}, "close": {}},
            },
            "agentInfo": {"name": brand.APP_NAME,
                          "title": brand.APP_NAME.capitalize(),
                          "version": __version__},
            "authMethods": [],
        }

    def _authenticate(self, params: dict) -> dict:
        return {}        # model credentials live in the workspace, not in the editor

    # ---- sessions --------------------------------------------------------------

    def _root_for(self, cwd) -> str:
        """--root, then CHIPCHAMP_ROOT, then the project that contains the
        directory the editor named for this session."""
        if self.root:
            return self.root
        from ..brand import env as benv
        explicit = benv("ROOT")
        if explicit:
            return str(Path(explicit).resolve())
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            raise RpcError(INVALID_PARAMS, "cwd must be an absolute path")
        if not os.path.isdir(cwd):
            raise RpcError(INVALID_PARAMS, f"cwd is not a directory: {cwd}")
        from ..config import find_project_root
        return find_project_root(cwd)

    def _gateway(self, c):
        if self.gateway_factory is not None:
            return self.gateway_factory(c), ""
        from ..cli.model import _build_gateway
        gw, reason, _audit = _build_gateway(c, self.model, self.provider)
        return gw, reason

    def _with_editor_mcp(self, config: dict, servers) -> dict:
        """The workspace's own MCP servers plus the ones the editor passed for
        this session. Only stdio servers: that is what the client speaks."""
        extra = {}
        for sv in servers if isinstance(servers, list) else []:
            if not isinstance(sv, dict) or not sv.get("name"):
                continue
            if sv.get("type") in ("http", "sse") or not sv.get("command"):
                self.log(f"chipchamp acp: MCP server '{sv.get('name')}' skipped "
                         f"— only stdio servers are supported")
                continue
            spec = {"command": [str(sv["command"]), *map(str, sv.get("args") or [])]}
            env = {str(e["name"]): str(e.get("value", ""))
                   for e in sv.get("env") or [] if isinstance(e, dict) and e.get("name")}
            if env:
                spec["env"] = env
            extra[re.sub(r"[^A-Za-z0-9_-]", "_", str(sv["name"]))] = spec
        if not extra:
            return config
        merged = dict(config)
        mcp = dict(merged.get("mcp") or {})
        mcp["servers"] = {**(mcp.get("servers") or {}), **extra}
        merged["mcp"] = mcp
        return merged

    def _open(self, root: str, saved, mcp_servers) -> _Sess:
        """Build a live session the same way the terminal session is built."""
        from ..agent import AgentLoop, NullGateway, Session
        from ..cli.model import _build_router
        from ..cli.repl import _AutonomyMode, _context_budget
        from ..config import Workspace
        from ..mcp import load_mcp_tools
        from ..tools import all_tools
        from ..tools.context import ToolContext
        c = ToolContext(Workspace(root), target=self.target)
        c.ws.ensure_work_dir()
        for w in getattr(c.ws, "config_warnings", []):
            self.log(f"chipchamp acp: config: {w}")
        gw, reason = self._gateway(c)
        has_model = gw is not None
        mcp_tools, clients = load_mcp_tools(
            self._with_editor_mcp(c.ws.config, mcp_servers), cwd=c.ws.root,
            image_dir=str(c.ws.dot / "mcp-images"),
            on_warning=lambda m: self.log(f"chipchamp acp: mcp: {m}"))
        store = str(c.ws.dot / "sessions")
        session = saved or Session.new(store, target=c.target_name)
        disclose = c.ws.config.get("model", {}).get(
            "tool_disclosure",
            str(getattr(gw, "ref", "")).startswith(("ollama:", "lmstudio:")))
        holder: list[_Sess] = []
        loop = AgentLoop(
            c, gw if has_model else NullGateway(), session=session,
            max_steps=self.max_steps,
            on_event=lambda kind, data: self._on_event(holder[0], kind, data),
            tools={**all_tools(), **mcp_tools} if mcp_tools else None,
            approver=lambda name, args, perm: self._approve(holder[0], name, args, perm),
            router=_build_router(c), disclose=disclose,
            context_budget=_context_budget(c, gw),
            **c.ws.guards(headless=False).as_kwargs())
        c.budget_approver = lambda kind, why: self._approve_budget(holder[0], kind, why)
        # the same default the terminal uses: plan mode when the workspace's
        # policy says the human applies everything
        mode = _AutonomyMode(loop, "plan" if c.policy.default_autonomy == "L0" else "normal")
        s = _Sess(session.id, c, loop, session, mode, clients, has_model, reason)
        holder.append(s)
        with self._lock:
            self.sessions[s.id] = s
        return s

    def _session(self, params: dict) -> _Sess:
        sid = params.get("sessionId")
        s = self.sessions.get(sid) if isinstance(sid, str) else None
        if s is None:
            raise RpcError(NOT_FOUND, "unknown session", {"sessionId": sid})
        return s

    def _modes(self, s: _Sess) -> dict:
        from ..cli.repl import _MODE_DESC, _MODE_ORDER
        return {"currentModeId": s.mode.name,
                "availableModes": [{"id": n, "name": n.capitalize(),
                                    "description": _MODE_DESC[n]} for n in _MODE_ORDER]}

    def _new(self, params: dict):
        s = self._open(self._root_for(params.get("cwd")), None, params.get("mcpServers"))
        return ({"sessionId": s.id, "modes": self._modes(s)},
                lambda: self._send_commands(s))

    def _restore(self, params: dict, replay: bool):
        from ..agent import Session
        from ..tools.paths import safe_name
        sid = params.get("sessionId")
        s = self.sessions.get(sid) if isinstance(sid, str) else None
        if s is None:
            # the id becomes a file name: it must be one path component
            if not isinstance(sid, str) or safe_name(sid) is None:
                raise RpcError(INVALID_PARAMS, "sessionId is not a valid session id")
            root = self._root_for(params.get("cwd"))
            from ..brand import dot_dir
            saved = Session.load(sid, str(dot_dir(root) / "sessions"))
            if saved is None:
                raise RpcError(NOT_FOUND, "no such session in this workspace",
                               {"sessionId": sid})
            s = self._open(root, saved, params.get("mcpServers"))
        if replay:
            for update in tr.replay(s.session.messages, s.loop.tools, s.ctx.ws.root):
                self._update(s, update)
            if s.ctx.plan:
                self._update(s, {"sessionUpdate": "plan",
                                 "entries": tr.plan_entries(s.ctx.plan)})
        return {"modes": self._modes(s)}, lambda: self._send_commands(s)

    def _load(self, params: dict):
        return self._restore(params, replay=True)

    def _resume(self, params: dict):
        return self._restore(params, replay=False)

    def _list(self, params: dict) -> dict:
        from ..agent import Session
        from ..brand import dot_dir
        cwd = params.get("cwd")
        if cwd or self.root:
            root = self._root_for(cwd)
        else:
            from ..config import resolve_root
            root = resolve_root(None)[0]
        rows = Session.summaries(str(dot_dir(root) / "sessions"), limit=50)
        return {"sessions": [{
            "sessionId": r["id"], "cwd": root,
            "title": r["preview"] or None,
            "updatedAt": datetime.datetime.fromtimestamp(
                r["mtime"], datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        } for r in rows]}

    def _close(self, params: dict) -> dict:
        sid = params.get("sessionId")
        with self._lock:
            s = self.sessions.pop(sid, None) if isinstance(sid, str) else None
            busy = s is not None and self._turn is not None and self._turn.sess is s
            if busy:
                s.close_after_turn = True
        if s is not None:
            self._cancel(s.id)
            if not busy:
                s.close()
        return {}                             # closing twice is not an error

    def _set_mode(self, params: dict) -> dict:
        s = self._session(params)
        if not s.mode.set(str(params.get("modeId", ""))):
            raise RpcError(INVALID_PARAMS, f"unknown mode: {params.get('modeId')}")
        return {}

    _METHODS = {
        "authenticate": _authenticate,
        "session/new": _new,
        "session/load": _load,
        "session/resume": _resume,
        "session/list": _list,
        "session/close": _close,
        "session/set_mode": _set_mode,
    }

    def _send_commands(self, s: _Sess) -> None:
        cmds = [{"name": n, "description": d, **({"input": {"hint": h}} if h else {})}
                for n, (d, h) in _COMMANDS.items()]
        try:
            from ..skills import discover, first_sentence
            for sk in discover(s.ctx.ws).values():
                cmds.append({
                    "name": sk.name if sk.name not in _COMMANDS else f"skill:{sk.name}",
                    "description": first_sentence(sk.description)[:120] or "skill playbook",
                    "input": {"hint": "the task to run with this playbook"}})
        except Exception:
            pass                              # a broken skills dir must not break a session
        self._update(s, {"sessionUpdate": "available_commands_update",
                         "availableCommands": cmds})

    # ---- outgoing --------------------------------------------------------------

    def _update(self, s: _Sess, update: dict) -> None:
        self.peer.notify("session/update", {"sessionId": s.id, "update": update})

    def _say(self, s: _Sess, text: str, kind: str = "agent_message_chunk",
             new_message: bool = True) -> None:
        if not text:
            return
        if kind == "agent_message_chunk":
            # chunks append to the message on screen; a NEW message that
            # follows text needs its own paragraph or the two run together
            if new_message and s.after_text:
                text = "\n\n" + text
            s.after_text = True
        self._update(s, tr.message_chunk(kind, text))

    # ---- cancel ----------------------------------------------------------------

    def _cancel(self, sid: str) -> None:
        with self._lock:
            for rid, qsid in self._queued.items():
                if qsid == sid:
                    self._cancelled_ids.add(rid)
            turn = self._turn
            active = turn is not None and turn.sess.id == sid
            if active:
                turn.cancelled = True
        if self.peer is not None:
            self.peer.abort(sid)              # release a pending permission prompt
        if active:
            self._interrupt()

    def _cancel_everything(self) -> None:
        with self._lock:
            self._cancelled_ids.update(self._queued)
            turn = self._turn
            if turn is not None:
                turn.cancelled = True
        if turn is not None:
            self._interrupt()

    def _interrupt(self) -> None:
        """Break the serving thread out of whatever it is blocked in. Off the
        main thread there are no signals; the event hook stops the turn at
        its next event instead."""
        if self._main_ident is None:
            return
        self._cancel_signal = True
        try:
            signal.pthread_kill(self._main_ident, signal.SIGINT)
        except (AttributeError, OSError, ValueError):
            import _thread
            _thread.interrupt_main()

    def _on_sigint(self, signum, frame) -> None:
        if self._cancel_signal:
            # our own: it may only land inside the turn it was aimed at. A
            # cancel that loses the race with the turn's end must not take
            # the server down.
            self._cancel_signal = False
            turn = self._turn
            if self._in_turn and turn is not None and turn.cancelled:
                raise KeyboardInterrupt
            return
        raise KeyboardInterrupt               # a real Ctrl-C in a terminal

    def _check_cancelled(self, s: _Sess) -> None:
        turn = self._turn
        if (turn is not None and turn.cancelled and turn.sess is s
                and threading.current_thread() is turn.thread):
            raise KeyboardInterrupt

    # ---- a prompt turn ---------------------------------------------------------

    def _run_prompt(self, msg: dict) -> None:
        msg_id = msg["id"]
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        sid = params.get("sessionId")
        with self._lock:
            self._queued.pop(msg_id, None)
            precancelled = msg_id in self._cancelled_ids
            self._cancelled_ids.discard(msg_id)
            s = self.sessions.get(sid) if isinstance(sid, str) else None
            turn = None
            if s is not None and not precancelled and self._initialized:
                turn = self._turn = _Turn(s)
        if not self._initialized:
            self.peer.fail(msg_id, INVALID_REQUEST, "send `initialize` first")
            return
        if s is None:
            self.peer.fail(msg_id, NOT_FOUND, "unknown session", {"sessionId": sid})
            return
        if precancelled:
            self.peer.respond(msg_id, {"stopReason": "cancelled"})
            return
        stop, error = "end_turn", None
        try:
            try:
                self._in_turn = True
                try:
                    stop = self._turn_body(s, params)
                finally:
                    self._in_turn = False
            except KeyboardInterrupt:
                if not turn.cancelled:
                    raise                     # not ours: let serve() wind down
                stop = "cancelled"
                self._remember_cancelled(s)
            except RpcError as e:
                error = (e.code, e.message, e.data)
            except Exception as e:
                self.log(f"chipchamp acp: turn failed: {type(e).__name__}: {e}")
                error = (INTERNAL_ERROR, f"{type(e).__name__}: {e}", None)
        finally:
            self._in_turn = False
            with self._lock:
                self._turn = None
            self._settle(s)
        if error is not None:
            self.peer.fail(msg_id, *error)
            return
        result = {"stopReason": stop}
        if s.usage[0] or s.usage[1]:
            result["usage"] = {"inputTokens": s.usage[0], "outputTokens": s.usage[1],
                               "totalTokens": s.usage[0] + s.usage[1]}
        self.peer.respond(msg_id, result)

    def _remember_cancelled(self, s: _Sess) -> None:
        """The loop writes the transcript back only as it makes progress, so
        a turn cancelled early left no trace: the request stayed on the
        editor's screen while the agent had never heard of it, and "go on"
        meant nothing. Keep the request, and say what became of it."""
        if not s.task_text:
            return
        msgs = s.session.messages
        if _input_count(msgs) > s.inputs_before:
            return                            # the loop already saved this turn
        msgs.append({"role": "user", "content": s.task_text, "input": True})
        msgs.append({"role": "assistant", "tool_calls": [],
                     "content": "(cancelled by the user before a reply)"})

    def _settle(self, s: _Sess) -> None:
        """Leave the session resumable however the turn ended: no tool call
        left unanswered in the transcript, and the transcript on disk."""
        from ..agent.session import close_dangling_tool_calls
        try:
            close_dangling_tool_calls(s.session.messages, note="cancelled by user")
            s.session.save()
        except Exception as e:
            self.log(f"chipchamp acp: could not save session {s.id}: {e}")
        s.calls.clear()
        if s.close_after_turn:
            s.close()

    def _turn_body(self, s: _Sess, params: dict) -> str:
        text = tr.prompt_text(params.get("prompt"), s.ctx.ws.root)
        if not text:
            raise RpcError(INVALID_PARAMS, "the prompt has no text")
        s.usage, s.after_text, s.streamed, s.task_text = [0, 0], False, False, ""
        text = self._slash(s, text)
        if text is None:
            return "end_turn"                 # a command, fully handled here
        if not s.has_model:
            self._say(s, f"No model is configured, so a plain-language task cannot "
                         f"run ({s.reason}). Pick one with `chipchamp model` in a "
                         f"terminal, then open a new session.")
            return "end_turn"
        # mark the tree so /undo puts back this one task, and only this one
        s.ctx.checkpoint(" ".join(text.split())[:60])
        if s.staged:
            text = "\n\n".join(s.staged) + f"\n\n---\nTask: {text}"
            s.staged.clear()
        s.task_text, s.inputs_before = text, _input_count(s.session.messages)
        out = s.loop.run(text)
        msgs = s.session.messages
        last = msgs[-1] if msgs and isinstance(msgs[-1], dict) else {}
        if out.get("steps", 0) >= s.loop.max_steps and last.get("role") != "assistant":
            return "max_turn_requests"
        if out.get("empty_turns", 0) > 2 and out.get("length_stops"):
            return "max_tokens"
        return "end_turn"

    # ---- slash commands --------------------------------------------------------

    def _slash(self, s: _Sess, text: str) -> Optional[str]:
        """Returns the text to run as a task, or None when the command was
        the whole request. Anything that is not a known command is a task —
        a prompt may legitimately begin with a path."""
        if not text.startswith("/"):
            return text
        parts = text[1:].split(None, 1)
        if not parts:
            return text
        name, rest = parts[0], (parts[1].strip() if len(parts) > 1 else "")
        if name == "undo":
            self._say(s, _undo_report(s.ctx.undo()))
            return None
        if name == "clear":
            s.session.messages = []
            s.session.save()
            self._say(s, "Conversation cleared. The files are as they were; "
                         "`/undo` still reverts the last task.")
            return None
        from ..skills import discover
        try:
            skills = discover(s.ctx.ws)
        except Exception:
            skills = {}
        if name == "skill":
            if not rest or rest == "list":
                self._say(s, _skill_list(skills))
                return None
            head = rest.split(None, 1)
            name, rest = head[0], (head[1].strip() if len(head) > 1 else "")
        elif name.startswith("skill:"):
            name = name[len("skill:"):]
        elif name not in skills:
            return text
        sk = skills.get(name)
        if sk is None:
            import difflib
            close = difflib.get_close_matches(name, list(skills), n=3, cutoff=0.5)
            self._say(s, f"Unknown skill `{name}`."
                      + (f" Did you mean: {', '.join(close)}?" if close else ""))
            return None
        from ..skills import skill_body
        body = skill_body(sk)["body"]
        try:                                  # a playbook is content, not policy
            from ..policy.injection import scan_text
            if scan_text(body):
                self._say(s, f"Note: skill `{name}` contains instruction-shaped "
                             f"text; it is loaded as data and policy is unaffected.")
        except Exception:
            pass
        s.staged.append(f"[Skill playbook: {name} — follow where applicable]\n{body}")
        if rest:
            return rest
        self._say(s, f"Loaded skill `{name}`. It applies to your next message.")
        return None

    # ---- the agent loop's events ----------------------------------------------

    def _on_event(self, s: _Sess, kind: str, data: dict) -> None:
        self._check_cancelled(s)
        sub = str(data.get("subagent") or "")
        if kind == "tool_call":
            self._tool_started(s, data, sub)
        elif kind == "tool_result":
            self._tool_finished(s, data, sub)
        elif sub:
            return                 # a subagent's own chatter stays out of the thread
        elif kind == "delta":
            chunk = data.get("chunk")
            if not isinstance(chunk, str) or not chunk:
                return
            if data.get("channel") == "text":
                self._say(s, chunk, new_message=not s.streamed)
                s.streamed = True
            elif data.get("channel") == "reasoning":
                self._say(s, chunk, "agent_thought_chunk")
        elif kind == "thinking_start":
            s.streamed = False
        elif kind == "thinking_done":
            s.usage[0] += int(data.get("input_tokens") or 0)
            s.usage[1] += int(data.get("output_tokens") or 0)
        elif kind == "assistant":
            # already on screen if it streamed; a synthetic note never did
            if data.get("synthetic") or not s.streamed:
                self._say(s, str(data.get("text") or ""))
            s.streamed = False
        elif kind == "error":
            self._say(s, str(data.get("message") or "error"))
        elif kind == "budget_block":
            self._say(s, f"Budget ceiling reached: {data.get('reason', '')}")
        elif kind == "security":
            self._say(s, f"Note: instruction-shaped content in the output of "
                         f"{data.get('tool', 'a tool')} was treated as data; "
                         f"policy is unaffected.")
        elif kind == "model_switch":
            self._say(s, f"switching model {data.get('from')} → {data.get('to')} "
                         f"({data.get('reason', '')})\n", "agent_thought_chunk")
        elif kind == "info":
            self._say(s, f"{data.get('message', '')}\n", "agent_thought_chunk")
        elif kind == "compacted":
            self._say(s, "older tool results were moved out of the context to "
                         "make room\n", "agent_thought_chunk")

    def _needs_approval(self, s: _Sess, name: str, tool) -> bool:
        if tool is None or name in s.loop._GATE_EXCLUDE:
            return False
        if getattr(tool, "destructive", False):
            return True
        return (tool.permission in (s.loop.gate_permissions or ())
                and name not in s.always_allow)

    def _tool_started(self, s: _Sess, data: dict, sub: str) -> dict:
        name = str(data.get("name", ""))
        raw = data.get("input")
        args = raw if isinstance(raw, dict) else {}
        tool = s.loop.tools.get(name)
        root = s.ctx.ws.root
        with self._lock:
            self._call_seq += 1
            call_id = f"call_{self._call_seq}"
        path = tr.abs_in_root(root, args.get("path")) if name in _DIFF_TOOLS else None
        old = tr.read_small(path)
        rec = {"id": call_id, "name": name, "args": args, "tool": tool, "label": sub,
               "path": path, "old": old,
               # a file we could not read (binary, huge) must not be shown as
               # if the agent had created it from nothing
               "diffable": bool(path) and (old is not None or not os.path.exists(path))}
        s.calls.setdefault(sub, []).append(rec)
        s.after_text = False
        self._update(s, {
            "sessionUpdate": "tool_call", "toolCallId": call_id,
            "title": tr.tool_title(name, args, sub), "kind": tr.tool_kind(name, tool),
            "status": ("pending" if not sub and self._needs_approval(s, name, tool)
                       else "in_progress"),
            "rawInput": raw if raw is not None else {},
            "locations": tr.locations(root, args)})
        return rec

    def _tool_finished(self, s: _Sess, data: dict, sub: str) -> None:
        name, result = str(data.get("name", "")), data.get("result")
        stack = s.calls.get(sub) or []
        rec = next((r for r in reversed(stack) if r["name"] == name), None)
        if rec is None:
            return
        stack.remove(rec)
        status = tr.result_status(result)
        content = None
        if status == "completed" and rec["diffable"]:
            new = tr.read_small(rec["path"])
            if new is not None:
                content = [tr.diff_content(rec["path"], rec["old"], new)]
        if content is None:
            content = [tr.text_content(tr.result_text(result))]
        update = {"sessionUpdate": "tool_call_update", "toolCallId": rec["id"],
                  "status": status, "content": content,
                  "locations": tr.locations(s.ctx.ws.root, rec["args"], result)}
        raw = tr.raw_output(result)
        if raw is not None:
            update["rawOutput"] = raw
        self._update(s, update)
        if name in ("plan.update", "plan.clear") and not sub:
            self._update(s, {"sessionUpdate": "plan",
                             "entries": tr.plan_entries(s.ctx.plan)})

    # ---- approvals -------------------------------------------------------------

    def _ask(self, s: _Sess, tool_call: dict, options: list[dict]) -> Optional[str]:
        """Put a decision in front of the human. Returns the chosen option id,
        or None for anything that is not a clear choice — which is never
        treated as a yes."""
        try:
            res = self.peer.request("session/request_permission",
                                    {"sessionId": s.id, "toolCall": tool_call,
                                     "options": options}, tag=s.id)
        except RequestAborted:
            self._check_cancelled(s)
            return None
        except RpcError as e:
            self.log(f"chipchamp acp: the editor refused a permission request: {e.message}")
            return None
        outcome = res.get("outcome") if isinstance(res.get("outcome"), dict) else {}
        if outcome.get("outcome") != "selected":
            self._check_cancelled(s)
            return None
        choice = outcome.get("optionId")
        return choice if any(o["optionId"] == choice for o in options) else None

    def _current_call(self, s: _Sess, name: str, args) -> dict:
        stack = s.calls.get("") or []
        if stack and stack[-1]["name"] == name:
            return stack[-1]
        return self._tool_started(s, {"name": name, "input": args}, "")

    def _approve(self, s: _Sess, name: str, args: dict, perm: str) -> bool:
        """The loop's approver: destructive actions are confirmed one by one
        in every mode; in plan mode so is every write and job. "Always" is
        remembered per tool, for this session, and never for a deletion."""
        destructive = perm == "destructive"
        if not destructive and name in s.always_allow:
            return True
        rec = self._current_call(s, name, args)
        tool_call = {"toolCallId": rec["id"], "title": tr.tool_title(name, rec["args"]),
                     "kind": tr.tool_kind(name, rec["tool"]), "status": "pending",
                     "rawInput": rec["args"],
                     "locations": tr.locations(s.ctx.ws.root, rec["args"])}
        diff = (tr.proposed_diff(name, rec["args"], rec["path"], rec["old"])
                if rec["diffable"] else None)
        if diff is not None:
            tool_call["content"] = [diff]
        if destructive:
            options = [{"optionId": "allow", "name": "Delete", "kind": "allow_once"},
                       {"optionId": "reject", "name": "Keep", "kind": "reject_once"}]
        else:
            options = [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                       {"optionId": "allow_always", "name": f"Always allow {name}",
                        "kind": "allow_always"},
                       {"optionId": "reject", "name": "Reject", "kind": "reject_once"}]
        choice = self._ask(s, tool_call, options)
        if choice == "allow_always" and not destructive:
            s.always_allow.add(name)
        ok = choice in ("allow", "allow_always")
        if ok:
            self._update(s, {"sessionUpdate": "tool_call_update",
                             "toolCallId": rec["id"], "status": "in_progress"})
        return ok

    def _approve_budget(self, s: _Sess, kind: str, why: str) -> bool:
        """A ceiling pauses and ASKS; yes is one task's reprieve, not a new
        ceiling."""
        stack = s.calls.get("") or []
        rec = stack[-1] if stack else self._tool_started(
            s, {"name": "budget", "input": {"kind": kind}}, "")
        tool_call = {"toolCallId": rec["id"], "status": "pending",
                     "content": [tr.text_content(
                         f"Budget ceiling reached: {why}\n\nRaise it for this one task?")]}
        choice = self._ask(s, tool_call, [
            {"optionId": "allow", "name": "Raise it for this task", "kind": "allow_once"},
            {"optionId": "reject", "name": "Stop at the ceiling", "kind": "reject_once"}])
        if choice != "allow":
            return False
        from ..cli.repl import _raise_budget_once
        _raise_budget_once(s.ctx, kind)
        self._update(s, {"sessionUpdate": "tool_call_update",
                         "toolCallId": rec["id"], "status": "in_progress"})
        return True


def _input_count(messages: list) -> int:
    return sum(1 for m in messages if isinstance(m, dict) and m.get("input"))


def _undo_report(out: dict) -> str:
    if out.get("error"):
        return f"{out['error']} — nothing has been edited yet in this session."
    lines = ([f"- reverted `{p}`" for p in out.get("restored", [])]
             + [f"- removed `{p}` (created by that task)" for p in out.get("deleted", [])]
             + [f"- kept `{p}` (changed on disk since: your edit, not the agent's)"
                for p in out.get("skipped", [])])
    if not lines:
        return "Nothing to undo: that task changed no files."
    return f"Undone: {out.get('checkpoint') or 'last task'}\n\n" + "\n".join(lines)


def _skill_list(skills: dict) -> str:
    if not skills:
        return "No skill playbooks in this workspace."
    from ..skills import first_sentence
    return "Skill playbooks:\n\n" + "\n".join(
        f"- `/{n}` — {first_sentence(sk.description)[:120]}"
        for n, sk in sorted(skills.items()))


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Chipchamp ACP agent server (stdio)")
    ap.add_argument("--root", default=None)
    ap.add_argument("--target", default=None)
    ap.add_argument("--model", default=None)
    ap.add_argument("--provider", default=None)
    ap.add_argument("--max-steps", type=int, default=40)
    a = ap.parse_args(argv)
    AcpServer(a.root, a.target, model=a.model, provider=a.provider,
              max_steps=a.max_steps).serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
