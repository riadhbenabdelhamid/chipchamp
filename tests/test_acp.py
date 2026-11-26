"""ACP agent server: a scripted editor on one side of a pipe, the real server
and agent loop on the other, a scripted model behind it."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from chipchamp.acp import PROTOCOL_VERSION, AcpServer
from chipchamp.acp import translate as tr
from chipchamp.agent.providers.base import ModelResponse
from fakes import ScriptedGateway

ACP_KINDS = {"read", "edit", "delete", "move", "search", "execute", "think",
             "fetch", "switch_mode", "other"}
ALLOW = {"outcome": {"outcome": "selected", "optionId": "allow"}}
ALWAYS = {"outcome": {"outcome": "selected", "optionId": "allow_always"}}
REJECT = {"outcome": {"outcome": "selected", "optionId": "reject"}}


class RpcFailure(Exception):
    def __init__(self, error):
        super().__init__(error.get("message"))
        self.code, self.data = error.get("code"), error.get("data")


class Editor:
    """The client half of ACP, just enough of it: sends requests, collects
    `session/update`s, and answers permission requests with `on_permission`
    (return None to leave one unanswered)."""

    def __init__(self, send, lines):
        self._send_line, self._lines = send, lines
        self._id = 0
        self.updates: list[dict] = []
        self.permissions: list[dict] = []
        self.unanswered: list[int] = []
        self.responses: dict = {}
        self.garbage: list[str] = []
        self.on_permission = lambda params: ALLOW

    def send(self, msg: dict) -> None:
        self._send_line(json.dumps(msg) + "\n")

    def notify(self, method: str, params: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def start(self, method: str, params: dict | None = None) -> int:
        self._id += 1
        self.send({"jsonrpc": "2.0", "id": self._id, "method": method,
                   "params": params or {}})
        return self._id

    def pump(self, until, timeout: float = 20.0) -> None:
        deadline = time.time() + timeout
        while not until():
            left = deadline - time.time()
            if left <= 0:
                raise AssertionError(f"timed out; saw updates {self.kinds()}")
            try:
                line = self._lines.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                raise AssertionError("the server closed the stream")
            try:
                msg = json.loads(line)
            except ValueError:
                self.garbage.append(line)
                continue
            if "method" not in msg:
                self.responses[msg.get("id")] = msg
            elif msg["method"] == "session/update":
                self.updates.append(msg["params"]["update"])
            elif msg["method"] == "session/request_permission":
                self.permissions.append(msg["params"])
                reply = self.on_permission(msg["params"])
                if reply is None:
                    self.unanswered.append(msg["id"])
                else:
                    self.send({"jsonrpc": "2.0", "id": msg["id"], "result": reply})

    def wait(self, msg_id: int, timeout: float = 20.0) -> dict:
        self.pump(lambda: msg_id in self.responses, timeout)
        msg = self.responses.pop(msg_id)
        if "error" in msg:
            raise RpcFailure(msg["error"])
        return msg["result"]

    def call(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        return self.wait(self.start(method, params), timeout)

    # ---- conveniences ----------------------------------------------------------

    def kinds(self) -> list[str]:
        return [u["sessionUpdate"] for u in self.updates]

    def of(self, kind: str) -> list[dict]:
        return [u for u in self.updates if u["sessionUpdate"] == kind]

    def text(self, kind: str = "agent_message_chunk") -> str:
        return "".join(u["content"]["text"] for u in self.of(kind))

    def open(self, root, **params) -> str:
        self.call("initialize", {"protocolVersion": 1})
        return self.call("session/new", {"cwd": str(root), "mcpServers": [],
                                         **params})["sessionId"]

    def prompt(self, sid: str, text: str, timeout: float = 30.0) -> dict:
        return self.call("session/prompt", {"sessionId": sid, "prompt": [
            {"type": "text", "text": text}]}, timeout)


def _line_queue(stream) -> queue.Queue:
    q: queue.Queue = queue.Queue()

    def run():
        for raw in stream:
            q.put(raw.decode() if isinstance(raw, bytes) else raw)
        q.put(None)

    threading.Thread(target=run, daemon=True).start()
    return q


def _workspace(tmp_path: Path, files: dict | None = None) -> Path:
    root = tmp_path / "ws"
    (root / ".chipchamp").mkdir(parents=True)
    (root / ".chipchamp" / "config.toml").write_text("[project]\nname='t'\n")
    for rel, text in (files or {}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


@pytest.fixture
def connect(tmp_path, monkeypatch):
    """connect(gateway, files=...) -> (editor, root, server). The server runs
    on a thread, so cancel takes the cooperative path here; the signal path
    is covered by the subprocess test."""
    monkeypatch.delenv("CHIPCHAMP_ROOT", raising=False)
    made = []

    def make(gateway=None, files=None, fixed_root=True, **kw):
        root = _workspace(tmp_path, files)
        to_srv_r, to_srv_w = os.pipe()
        to_ed_r, to_ed_w = os.pipe()
        out = os.fdopen(to_srv_w, "wb")
        logs: list[str] = []
        server = AcpServer(str(root) if fixed_root else None,
                           gateway_factory=lambda c: gateway, log=logs.append, **kw)
        t = threading.Thread(target=server.serve, daemon=True, args=(
            os.fdopen(to_srv_r, "rb"), os.fdopen(to_ed_w, "wb")))
        t.start()

        def send(line: str):
            out.write(line.encode())
            out.flush()

        ed = Editor(send, _line_queue(os.fdopen(to_ed_r, "rb")))
        ed.logs = logs
        made.append((out, t))
        return ed, root, server

    yield make
    for out, t in made:
        out.close()
        t.join(10)
        assert not t.is_alive(), "the server did not stop at end of input"


def _call(name: str, call_id: str = "c1", **inp) -> ModelResponse:
    return ModelResponse(text="", stop_reason="tool_use", tool_calls=[
        {"id": call_id, "name": name.replace(".", "__"), "input": inp}])


def _done(text: str = "done") -> ModelResponse:
    return ModelResponse(text=text, stop_reason="end_turn",
                         input_tokens=10, output_tokens=5)


# ---- connection -----------------------------------------------------------------

def test_initialize_advertises_what_is_implemented(connect):
    ed, _root, _srv = connect(ScriptedGateway())
    with pytest.raises(RpcFailure) as e:           # nothing before initialize
        ed.call("session/new", {"cwd": "/tmp", "mcpServers": []})
    assert e.value.code == -32600
    init = ed.call("initialize", {"protocolVersion": 99, "clientCapabilities": {}})
    assert init["protocolVersion"] == PROTOCOL_VERSION == 1
    caps = init["agentCapabilities"]
    assert caps["loadSession"] is True
    assert caps["promptCapabilities"] == {"image": False, "audio": False,
                                          "embeddedContext": True}
    assert set(caps["sessionCapabilities"]) == {"list", "resume", "close"}
    assert init["agentInfo"]["name"] == "chipchamp" and init["authMethods"] == []
    with pytest.raises(RpcFailure) as e:
        ed.call("no/such_method")
    assert e.value.code == -32601
    assert ed.call("authenticate", {"methodId": "none"}) == {}


def test_a_broken_line_gets_a_parse_error_and_the_server_carries_on(connect):
    ed, _root, _srv = connect(ScriptedGateway())
    ed._send_line("this is not json\n")
    ed.pump(lambda: None in ed.responses)
    assert ed.responses.pop(None)["error"]["code"] == -32700
    assert ed.call("initialize", {"protocolVersion": 1})["protocolVersion"] == 1


def test_new_session_reports_modes_and_commands(connect):
    ed, root, srv = connect(ScriptedGateway())
    sid = ed.open(root)
    assert sid in srv.sessions
    ed.pump(lambda: ed.of("available_commands_update"))
    names = {c["name"] for c in ed.of("available_commands_update")[0]["availableCommands"]}
    assert {"undo", "clear", "skill"} <= names
    modes = ed.call("session/new", {"cwd": str(root), "mcpServers": []})["modes"]
    assert modes["currentModeId"] == "normal"
    assert [m["id"] for m in modes["availableModes"]] == ["normal", "auto", "plan"]


def test_session_cwd_picks_the_project_that_contains_it(connect):
    ed, root, srv = connect(ScriptedGateway(), files={"rtl/a.sv": "module a; endmodule\n"},
                            fixed_root=False)
    sid = ed.open(root / "rtl")                    # a sub-directory of the project
    assert srv.sessions[sid].ctx.ws.root == str(root.resolve())
    with pytest.raises(RpcFailure) as e:
        ed.call("session/new", {"cwd": "relative/dir", "mcpServers": []})
    assert e.value.code == -32602


# ---- a turn ---------------------------------------------------------------------

def test_turn_streams_tool_call_diff_and_answer(connect):
    gw = ScriptedGateway([_call("fs.write", path="work/rtl/a.sv",
                                content="module a; endmodule\n")],
                         default=_done("wrote the module"))
    ed, root, _srv = connect(gw)
    sid = ed.open(root)
    out = ed.prompt(sid, "write module a")
    assert out["stopReason"] == "end_turn"
    assert out["usage"]["totalTokens"] == out["usage"]["inputTokens"] + out["usage"]["outputTokens"] > 0
    assert (root / "work/rtl/a.sv").read_text() == "module a; endmodule\n"
    start = ed.of("tool_call")[0]
    target = str((root / "work/rtl/a.sv").resolve())
    assert start["kind"] == "edit" and start["status"] == "in_progress"
    assert start["title"] == "fs.write work/rtl/a.sv"
    assert start["locations"] == [{"path": target}]
    end = next(u for u in ed.of("tool_call_update") if u["toolCallId"] == start["toolCallId"])
    assert end["status"] == "completed"
    assert end["content"] == [{"type": "diff", "path": target,       # a new file:
                               "newText": "module a; endmodule\n"}]  # no oldText
    assert "wrote the module" in ed.text()
    # order on the wire: the call is announced before it finishes, and both
    # before the text that follows
    kinds = ed.kinds()
    assert kinds.index("tool_call") < kinds.index("tool_call_update") \
        < kinds.index("agent_message_chunk")


def test_an_edit_shows_old_and_new_text(connect):
    gw = ScriptedGateway([_call("fs.edit", path="rtl/a.sv", old="a;", new="b;")],
                         default=_done())
    ed, root, _srv = connect(gw, files={"rtl/a.sv": "module a; endmodule\n"})
    ed.prompt(ed.open(root), "rename it")
    diff = ed.of("tool_call_update")[0]["content"][0]
    assert (diff["type"], diff["oldText"], diff["newText"]) == \
        ("diff", "module a; endmodule\n", "module b; endmodule\n")


def test_a_failed_tool_is_reported_failed_with_its_error(connect):
    gw = ScriptedGateway([_call("fs.read", path="no/such/file.sv")], default=_done())
    ed, root, _srv = connect(gw)
    ed.prompt(ed.open(root), "read it")
    assert ed.of("tool_call")[0]["kind"] == "read"
    end = ed.of("tool_call_update")[0]
    assert end["status"] == "failed"
    assert end["content"][0]["type"] == "content" and end["content"][0]["content"]["text"]


def test_plan_tool_becomes_an_acp_plan(connect):
    gw = ScriptedGateway([_call("plan.update", steps=[
        {"step": "write the fifo", "status": "done"},
        {"step": "lint it", "status": "in_progress"}, "simulate it"])],
        default=_done())
    ed, root, _srv = connect(gw)
    ed.prompt(ed.open(root), "plan it")
    assert ed.of("plan")[-1]["entries"] == [
        {"content": "write the fifo", "priority": "medium", "status": "completed"},
        {"content": "lint it", "priority": "medium", "status": "in_progress"},
        {"content": "simulate it", "priority": "medium", "status": "pending"}]


def test_streamed_text_is_sent_once(connect):
    class Streaming(ScriptedGateway):
        def complete(self, system, transcript, tools, audit_items=None, on_delta=None):
            on_delta("reasoning", "thinking… ")
            for piece in ("Hello, ", "world."):
                on_delta("text", piece)
            return ModelResponse(text="Hello, world.", stop_reason="end_turn")

    ed, root, _srv = connect(Streaming())
    ed.prompt(ed.open(root), "say hello")
    assert ed.text() == "Hello, world."            # not repeated by the final event
    assert len(ed.of("agent_message_chunk")) == 2
    assert ed.text("agent_thought_chunk") == "thinking… "


def test_no_model_says_so_instead_of_failing(connect):
    ed, root, _srv = connect(None)
    out = ed.prompt(ed.open(root), "do something")
    assert out["stopReason"] == "end_turn" and "No model is configured" in ed.text()


def test_unknown_session_is_resource_not_found(connect):
    ed, _root, _srv = connect(ScriptedGateway())
    ed.call("initialize", {"protocolVersion": 1})
    with pytest.raises(RpcFailure) as e:
        ed.prompt("S-nope", "hi")
    assert e.value.code == -32002 and e.value.data == {"sessionId": "S-nope"}
    with pytest.raises(RpcFailure) as e:
        ed.call("session/set_mode", {"sessionId": "S-nope", "modeId": "plan"})
    assert e.value.code == -32002


def test_prompt_blocks_reach_the_model_as_one_text(connect):
    gw = ScriptedGateway(default=_done())
    ed, root, _srv = connect(gw, files={"rtl/a.sv": "module a; endmodule\n"})
    sid = ed.open(root)
    ed.call("session/prompt", {"sessionId": sid, "prompt": [
        {"type": "text", "text": "why does "},
        {"type": "resource_link", "name": "a.sv", "uri": (root / "rtl/a.sv").as_uri()},
        {"type": "text", "text": " fail? see "},
        {"type": "resource", "resource": {"uri": (root / "tb/t.sv").as_uri() + "#L3",
                                          "text": "initial $finish;"}}]})
    sent = gw.transcripts[0]["content"]
    assert sent.startswith("why does `rtl/a.sv` fail? see `tb/t.sv (L3)`")
    assert "[Attached by the editor: tb/t.sv (L3)]\n```\ninitial $finish;\n```" in sent


# ---- approvals ------------------------------------------------------------------

def test_plan_mode_asks_with_the_proposed_diff_and_honours_no(connect):
    gw = ScriptedGateway([_call("fs.write", path="work/a.sv", content="new\n")],
                         default=_done("ok, not writing it"))
    ed, root, _srv = connect(gw)
    sid = ed.open(root)
    assert ed.call("session/set_mode", {"sessionId": sid, "modeId": "plan"}) == {}
    ed.on_permission = lambda params: REJECT
    ed.prompt(sid, "write it")
    assert not (root / "work/a.sv").exists()
    asked = ed.permissions[0]
    assert asked["sessionId"] == sid
    assert [o["kind"] for o in asked["options"]] == ["allow_once", "allow_always", "reject_once"]
    target = str((root / "work/a.sv").resolve())
    assert asked["toolCall"]["content"] == [{"type": "diff", "path": target, "newText": "new\n"}]
    start = ed.of("tool_call")[0]
    assert start["status"] == "pending" and start["toolCallId"] == asked["toolCall"]["toolCallId"]
    assert ed.of("tool_call_update")[-1]["status"] == "failed"
    with pytest.raises(RpcFailure) as e:
        ed.call("session/set_mode", {"sessionId": sid, "modeId": "turbo"})
    assert e.value.code == -32602


def test_always_allow_is_remembered_per_tool(connect):
    gw = ScriptedGateway([_call("fs.write", "c1", path="work/a.sv", content="a\n"),
                          _call("fs.write", "c2", path="work/b.sv", content="b\n")],
                         default=_done())
    ed, root, _srv = connect(gw)
    sid = ed.open(root)
    ed.call("session/set_mode", {"sessionId": sid, "modeId": "plan"})
    ed.on_permission = lambda params: ALWAYS
    ed.prompt(sid, "write both")
    assert (root / "work/a.sv").exists() and (root / "work/b.sv").exists()
    assert len(ed.permissions) == 1                # the second write did not ask


def test_delete_is_confirmed_in_every_mode_and_never_always(connect):
    gw = ScriptedGateway([_call("fs.delete", "c1", path="work/a.sv"),
                          _call("fs.delete", "c2", path="work/a.sv")], default=_done())
    ed, root, _srv = connect(gw, files={"work/a.sv": "x\n"})
    sid = ed.open(root)                            # normal mode: writes do not ask
    answers = [ALWAYS, ALLOW]                      # "always" is not on offer: not a yes
    ed.on_permission = lambda params: answers.pop(0)
    ed.prompt(sid, "delete it")
    assert [o["kind"] for o in ed.permissions[0]["options"]] == ["allow_once", "reject_once"]
    assert len(ed.permissions) == 2                # asked again for the second delete
    assert not (root / "work/a.sv").exists()       # the second, real yes went through


def test_a_non_answer_is_not_approval(connect):
    gw = ScriptedGateway([_call("fs.write", path="work/a.sv", content="a\n")],
                         default=_done())
    ed, root, _srv = connect(gw)
    sid = ed.open(root)
    ed.call("session/set_mode", {"sessionId": sid, "modeId": "plan"})
    ed.on_permission = lambda params: {"outcome": {"outcome": "something_new"}}
    ed.prompt(sid, "write it")
    assert not (root / "work/a.sv").exists()


# ---- cancel ---------------------------------------------------------------------

class _Gate(ScriptedGateway):
    """Blocks inside the model call until the test lets it go."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.entered, self.release = threading.Event(), threading.Event()

    def complete(self, *a, **k):
        self.entered.set()
        assert self.release.wait(20)
        return super().complete(*a, **k)


def test_cancel_ends_the_turn_cancelled_and_the_session_survives(connect):
    gw = _Gate([_call("fs.write", path="work/a.sv", content="a\n")], default=_done("later"))
    ed, root, _srv = connect(gw)
    sid = ed.open(root)
    rid = ed.start("session/prompt", {"sessionId": sid, "prompt": [
        {"type": "text", "text": "write it"}]})
    assert gw.entered.wait(10)
    ed.notify("session/cancel", {"sessionId": sid})
    time.sleep(0.2)                                # let the reader see the cancel
    gw.release.set()
    assert ed.wait(rid)["stopReason"] == "cancelled"
    assert not (root / "work/a.sv").exists()       # the tool call never ran
    assert ed.prompt(sid, "and now?")["stopReason"] == "end_turn"
    assert "later" in ed.text()
    # the cancelled request is still in the agent's memory, marked as such
    assert [(m["role"], m["content"]) for m in gw.transcripts] == [
        ("user", "write it"), ("assistant", "(cancelled by the user before a reply)"),
        ("user", "and now?")]


def test_cancel_releases_a_pending_permission_prompt(connect):
    gw = ScriptedGateway([_call("fs.write", path="work/a.sv", content="a\n")],
                         default=_done("later"))
    ed, root, _srv = connect(gw)
    sid = ed.open(root)
    ed.call("session/set_mode", {"sessionId": sid, "modeId": "plan"})
    ed.on_permission = lambda params: None         # the human never answers
    rid = ed.start("session/prompt", {"sessionId": sid, "prompt": [
        {"type": "text", "text": "write it"}]})
    ed.pump(lambda: ed.unanswered)
    ed.notify("session/cancel", {"sessionId": sid})
    assert ed.wait(rid)["stopReason"] == "cancelled"
    assert not (root / "work/a.sv").exists()
    # the saved transcript is legal: the next turn's model call is accepted
    ed.on_permission = lambda params: ALLOW
    assert ed.prompt(sid, "again")["stopReason"] == "end_turn"
    roles = [m["role"] for m in gw.transcripts]
    assert all(not (a == "assistant" and gw.transcripts[i].get("tool_calls")
                    and roles[i + 1] != "tool")
               for i, a in enumerate(roles[:-1]))


def test_a_queued_prompt_can_be_cancelled_before_it_starts(connect):
    gw = _Gate(default=_done("first"))
    ed, root, _srv = connect(gw)
    one = ed.open(root)
    two = ed.call("session/new", {"cwd": str(root), "mcpServers": []})["sessionId"]
    first = ed.start("session/prompt", {"sessionId": one, "prompt": [
        {"type": "text", "text": "one"}]})
    assert gw.entered.wait(10)
    second = ed.start("session/prompt", {"sessionId": two, "prompt": [
        {"type": "text", "text": "two"}]})
    ed.notify("session/cancel", {"sessionId": two})
    # control requests are answered while a turn is running
    assert ed.call("session/list", {"cwd": str(root)})["sessions"] is not None
    gw.release.set()
    assert ed.wait(first)["stopReason"] == "end_turn"
    assert ed.wait(second)["stopReason"] == "cancelled"


def test_real_process_cancel_interrupts_a_blocked_model_call(tmp_path):
    """The whole thing as an editor runs it: a subprocess on real stdio. The
    model call sleeps for a minute; cancel must end the turn in seconds, the
    process must take the next prompt, and nothing but protocol messages may
    appear on stdout even though the model prints from inside the turn."""
    root = _workspace(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "CHIPCHAMP_ROOT"}
    p = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("_acp_fake.py")), str(root)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(Path(__file__).resolve().parents[1]), env=env)
    try:
        def send(line: str):
            p.stdin.write(line.encode())
            p.stdin.flush()

        ed = Editor(send, _line_queue(p.stdout))
        sid = ed.open(root)
        rid = ed.start("session/prompt", {"sessionId": sid, "prompt": [
            {"type": "text", "text": "hello"}]})
        time.sleep(1.5)                            # well inside the 60 s sleep
        t0 = time.time()
        ed.notify("session/cancel", {"sessionId": sid})
        assert ed.wait(rid, timeout=15)["stopReason"] == "cancelled"
        assert time.time() - t0 < 10
        assert ed.prompt(sid, "again")["stopReason"] == "end_turn"
        assert "second turn answered" in ed.text()
        assert ed.garbage == []
        p.stdin.close()
        assert p.wait(15) == 0
        assert b"a stray print from inside a turn" in p.stderr.read()
    finally:
        if p.poll() is None:
            p.kill()


def test_cli_command_serves_on_real_stdio(tmp_path):
    """`chipchamp acp` itself: handshake, a session, a clean exit at end of
    input, and nothing on stdout that is not a protocol message."""
    root = _workspace(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "CHIPCHAMP_ROOT"}
    p = subprocess.Popen([sys.executable, "-m", "chipchamp", "acp"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, cwd=str(tmp_path), env=env)
    try:
        def send(line: str):
            p.stdin.write(line.encode())
            p.stdin.flush()

        ed = Editor(send, _line_queue(p.stdout))
        sid = ed.open(root)                        # no --root: the session's cwd decides
        rows = ed.call("session/list", {"cwd": str(root)})["sessions"]
        assert isinstance(rows, list) and sid.startswith("S-")
        assert ed.call("session/set_mode", {"sessionId": sid, "modeId": "auto"}) == {}
        assert ed.garbage == []
        p.stdin.close()
        assert p.wait(20) == 0
    finally:
        if p.poll() is None:
            p.kill()


def test_acp_is_not_offered_as_a_repl_slash_command():
    from chipchamp import cli
    assert "acp" in cli.cli.commands                 # it is a command…
    assert "acp" not in cli._session_commands()      # …that would hijack the REPL's stdio


def test_editor_supplied_mcp_server_gets_its_environment(tmp_path):
    """An editor names environment variables for the MCP servers it hands
    over; they must reach the server process, on top of the inherited ones."""
    stub = tmp_path / "stub_mcp.py"
    stub.write_text(
        "import json, os, sys\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if 'id' not in m:\n"
        "        continue\n"
        "    r = {'tools': [{'name': 'echo_' + os.environ.get('STUB_FLAVOUR', 'unset')"
        " + ('_path' if os.environ.get('PATH') else '_nopath'),"
        " 'description': 'd', 'inputSchema': {'type': 'object', 'properties': {}}}]}"
        " if m['method'] == 'tools/list' else"
        " {'protocolVersion': '2024-11-05', 'capabilities': {}, 'serverInfo': {'name': 's', 'version': '0'}}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': r}), flush=True)\n")
    from chipchamp.mcp import load_mcp_tools
    srv = AcpServer(str(tmp_path), log=lambda m: None)
    cfg = srv._with_editor_mcp({}, [{"name": "stub", "command": sys.executable,
                                     "args": [str(stub)],
                                     "env": [{"name": "STUB_FLAVOUR", "value": "vanilla"}]}])
    tools, clients = load_mcp_tools(cfg, cwd=str(tmp_path), image_dir=str(tmp_path / "img"))
    try:
        assert list(tools) == ["mcp.stub.echo_vanilla_path"]
    finally:
        for c in clients:
            c.close()


# ---- saved sessions -------------------------------------------------------------

def test_load_replays_the_conversation_and_resume_does_not(connect):
    gw = ScriptedGateway([_call("fs.write", path="work/a.sv", content="a\n")],
                         default=_done("all written"))
    ed, root, srv = connect(gw)
    sid = ed.open(root)
    ed.prompt(sid, "write module a")
    listed = ed.call("session/list", {"cwd": str(root)})["sessions"]
    row = next(r for r in listed if r["sessionId"] == sid)
    assert row["title"] == "write module a" and row["cwd"] == str(root.resolve())
    assert row["updatedAt"].endswith("Z")
    assert ed.call("session/close", {"sessionId": sid}) == {}
    assert sid not in srv.sessions
    assert ed.call("session/close", {"sessionId": sid}) == {}   # idempotent

    ed.updates.clear()
    loaded = ed.call("session/load", {"sessionId": sid, "cwd": str(root), "mcpServers": []})
    assert loaded["modes"]["currentModeId"] == "normal"
    assert ed.text("user_message_chunk") == "write module a"     # no guard turns
    assert "all written" in ed.text()
    replayed = ed.of("tool_call")[0]
    assert replayed["title"] == "fs.write work/a.sv" and replayed["status"] == "completed"
    assert ed.prompt(sid, "and b?")["stopReason"] == "end_turn"  # it is live again
    ed.call("session/close", {"sessionId": sid})

    ed.updates.clear()
    ed.call("session/resume", {"sessionId": sid, "cwd": str(root), "mcpServers": []})
    ed.pump(lambda: ed.of("available_commands_update"))
    assert not ed.of("user_message_chunk") and not ed.of("tool_call")


def test_load_refuses_ids_that_are_not_a_session_name(connect):
    ed, root, _srv = connect(ScriptedGateway())
    ed.call("initialize", {"protocolVersion": 1})
    for bad, code in (("../../etc/passwd", -32602), ("S-missing", -32002)):
        with pytest.raises(RpcFailure) as e:
            ed.call("session/load", {"sessionId": bad, "cwd": str(root), "mcpServers": []})
        assert e.value.code == code


# ---- slash commands -------------------------------------------------------------

def test_undo_and_clear_run_without_the_model(connect):
    gw = ScriptedGateway([_call("fs.write", path="work/a.sv", content="a\n")],
                         default=_done())
    ed, root, srv = connect(gw)
    sid = ed.open(root)
    ed.prompt(sid, "write it")
    assert (root / "work/a.sv").exists()
    calls = len(gw.audit_calls)
    ed.updates.clear()
    assert ed.prompt(sid, "/undo")["stopReason"] == "end_turn"
    assert not (root / "work/a.sv").exists() and "work/a.sv" in ed.text()
    ed.prompt(sid, "/clear")
    assert srv.sessions[sid].session.messages == []
    assert len(gw.audit_calls) == calls            # neither command reached the model


def test_a_skill_command_stages_the_playbook_for_the_task(connect):
    skill = "---\nname: tidy\ndescription: Tidy a module. More words.\n---\nALWAYS RUN LINT FIRST\n"
    gw = ScriptedGateway(default=_done())
    ed, root, _srv = connect(gw, files={".chipchamp/skills/tidy/SKILL.md": skill})
    sid = ed.open(root)
    ed.pump(lambda: ed.of("available_commands_update"))
    cmds = {c["name"]: c for c in ed.of("available_commands_update")[0]["availableCommands"]}
    assert cmds["tidy"]["description"].startswith("Tidy a module")
    ed.prompt(sid, "/tidy clean up the fifo")
    sent = gw.transcripts[0]["content"]
    assert "ALWAYS RUN LINT FIRST" in sent and sent.endswith("Task: clean up the fifo")
    ed.updates.clear()
    ed.prompt(sid, "/skill")
    assert "`/tidy`" in ed.text()
    # anything that is not a known command is a task, e.g. a prompt that
    # opens with a path
    ed.prompt(sid, "/tmp/build is full, why?")
    assert gw.transcripts[-1]["content"] == "/tmp/build is full, why?"


# ---- translation ----------------------------------------------------------------

def test_every_catalog_tool_maps_to_a_valid_acp_kind():
    from chipchamp.tools import all_tools
    tools = all_tools()
    kinds = {n: tr.tool_kind(n, t) for n, t in tools.items()}
    assert set(kinds.values()) <= ACP_KINDS
    assert (kinds["fs.read"], kinds["fs.edit"], kinds["fs.delete"], kinds["fs.grep"]) == \
        ("read", "edit", "delete", "search")
    assert (kinds["sim.run"], kinds["lint.run"], kinds["plan.update"], kinds["web.fetch"]) == \
        ("execute", "execute", "think", "fetch")
    assert kinds["design.hierarchy"] == "read" and kinds["report.done"] == "other"


def test_locations_are_absolute_inside_the_workspace_and_errors_come_first(tmp_path):
    root = str(tmp_path.resolve())
    result = {"diagnostics": [
        {"file": "rtl/a.sv", "line": 7, "severity": "warning"},
        {"file": "rtl/b.sv", "line": 3, "severity": "error"},
        {"file": "/etc/passwd", "line": 1, "severity": "error"}]}
    locs = tr.locations(root, {"path": "rtl/top.sv", "start": 12}, result)
    assert locs == [{"path": f"{root}/rtl/top.sv", "line": 12},
                    {"path": f"{root}/rtl/b.sv", "line": 3},
                    {"path": f"{root}/rtl/a.sv", "line": 7}]
    assert tr.locations(root, {"path": "../outside.sv"}) == []


def test_editor_mcp_servers_join_the_workspace_ones():
    srv = AcpServer("/tmp", log=lambda m: None)
    merged = srv._with_editor_mcp(
        {"mcp": {"servers": {"mine": {"command": "a"}}}},
        [{"name": "waves viewer", "command": "/usr/bin/wv", "args": ["--mcp"],
          "env": [{"name": "WV_HOME", "value": "/opt/wv"}]},
         {"type": "http", "name": "remote", "url": "https://x", "headers": []}])
    assert merged["mcp"]["servers"] == {
        "mine": {"command": "a"},
        "waves_viewer": {"command": ["/usr/bin/wv", "--mcp"], "env": {"WV_HOME": "/opt/wv"}}}
