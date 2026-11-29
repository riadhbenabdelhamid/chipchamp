"""Limits follow the model and the config, not built-in numbers: sizes are
derived from the real context window, steps are unlimited unless set, and a
subagent's work survives however it ends."""
from __future__ import annotations

import http.server
import json
import threading
from types import SimpleNamespace as NS

import pytest

from chipchamp import limits
from chipchamp.agent import AgentLoop, working_set
from chipchamp.agent.orchestrator import Orchestrator, SubagentTask
from chipchamp.agent.providers.base import ModelResponse
from chipchamp.tools.meta_tools import spawn_result
from fakes import ScriptedGateway, TimeoutGateway, tmp_ctx


# ---- sizes from the window --------------------------------------------------

@pytest.fixture
def server():
    """A stand-in model server: answers the two endpoints that state a window."""
    replies = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = replies.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.end_headers()
            self.wfile.write(json.dumps(body or {}).encode())

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    limits.forget_probes()
    yield replies, f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()
    srv.server_close()
    limits.forget_probes()


def _gw(base, name="llamacpp", model="m", local=True, options=None):
    prov = NS(config=NS(base_url=base, local=local, name=name),
              _headers=lambda: {})
    return NS(provider=prov, model=model, options=options or {})


def test_unknown_window_keeps_the_old_sizes():
    got = limits.limits_for(NS(), {})
    assert (got.transcript_chars, got.result_chars, got.read_chars) == (60_000, 12_000, 8_000)
    assert got.window_tokens == 0 and got.slots == 0
    assert got.evict_to_chars == 36_000


def test_sizes_follow_the_window_the_server_reports(server):
    replies, base = server
    replies["/props"] = {"default_generation_settings": {"n_ctx": 65536},
                         "total_slots": 4}
    got = limits.limits_for(_gw(base), {})
    assert (got.window_tokens, got.window_source, got.slots) == (65536, "server", 4)
    assert got.transcript_chars == int(65536 * 3.6 * 0.55) == 129_761
    assert got.result_chars == 25_952 and got.read_chars == 17_301
    assert "65,536-token window (reported by the server)" in got.describe()


def test_lm_studio_states_the_loaded_context_per_model(server):
    replies, base = server
    replies["/api/v0/models/qwen/coder"] = {"loaded_context_length": 16384,
                                            "max_context_length": 262144}
    got = limits.limits_for(_gw(base, name="lmstudio", model="qwen/coder"), {})
    assert got.window_tokens == 16384 and got.window_source == "server"
    assert got.transcript_chars == int(16384 * 3.6 * 0.55)


def test_a_declared_window_beats_the_server_and_explicit_sizes_beat_both(server):
    replies, base = server
    replies["/props"] = {"default_generation_settings": {"n_ctx": 65536}, "total_slots": 2}
    got = limits.limits_for(_gw(base, options={"num_ctx": 8192}), {})
    assert (got.window_tokens, got.window_source) == (8192, "config")
    assert got.transcript_chars == int(8192 * 3.6 * 0.55) and got.slots == 2
    assert got.result_chars == 4_000 and got.read_chars == 3_000      # the floors
    got = limits.limits_for(_gw(base), {"model": {
        "context_chars": 200_000, "result_chars": 9_000, "read_chars": 5_000}})
    assert (got.transcript_chars, got.result_chars, got.read_chars) == (200_000, 9_000, 5_000)
    # never evict, but one result is still sized from the real window
    got = limits.limits_for(_gw(base), {"model": {"context_chars": 0}})
    assert got.transcript_chars == 0 and got.result_chars == 25_952


def test_a_silent_or_remote_server_is_not_a_failure(server):
    replies, base = server                      # no /props reply: 404
    assert limits.limits_for(_gw(base), {}).transcript_chars == 60_000
    limits.forget_probes()
    dead = _gw("http://127.0.0.1:9/v1")         # nothing listens there
    assert limits.limits_for(dead, {}).window_tokens == 0
    replies["/props"] = {"default_generation_settings": {"n_ctx": 65536}}
    limits.forget_probes()
    assert limits.server_window(_gw(base, local=False)) == (0, 0)   # never asked
    assert limits.server_window(_gw(base, name="ollama")) == (0, 0)


def test_a_file_read_and_a_tool_result_use_the_session_sizes(tmp_path):
    ctx = tmp_ctx(tmp_path, files={"rtl/big.sv": "\n".join(f"wire w{i};" for i in range(4000))})
    from chipchamp.tools import all_tools
    from chipchamp.tools.executor import stringify
    read = all_tools()["fs.read"].handler
    short = read(ctx, path="rtl/big.sv")["content"]
    assert 8_000 <= len(short) < 8_100 and "truncated" in short
    ctx.limits = limits.Limits(read_chars=20_000, result_chars=30_000)
    long = read(ctx, path="rtl/big.sv")
    assert 20_000 <= len(long["content"]) < 20_100
    assert len(stringify(long)) == 12_000                 # the old fixed cap
    assert 20_000 < len(stringify(long, ctx.limits.result_chars)) <= 30_000


# ---- eviction in batches ----------------------------------------------------

def _transcript(n, size=3000):
    t = [{"role": "user", "content": "task", "input": True}]
    for i in range(n):
        t.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": str(i), "name": "fs__read", "input": {"path": f"f{i}.sv"}}]})
        t.append({"role": "tool", "content": [
            {"id": str(i), "name": "fs.read",
             "output": json.dumps({"path": f"f{i}.sv", "content": "x" * size})}]})
    return t


def test_eviction_goes_below_the_budget_so_the_next_step_does_not_repeat_it():
    t = _transcript(12)
    size = lambda x: working_set.compact(x, budget_chars=10**9)[1]["before"]
    budget = size(t) - 100                          # just over
    out, rep = working_set.compact(t, budget_chars=budget,
                                   target_chars=int(budget * 0.6))
    assert rep["compacted"] and rep["after"] <= budget * 0.6
    grown = out + _transcript(1)[1:]                # one more read arrives
    again, rep2 = working_set.compact(grown, budget_chars=budget,
                                      target_chars=int(budget * 0.6))
    assert not rep2["compacted"] and again is grown  # nothing rewritten
    # stopping at the budget (the old behaviour) evicts again at once
    tight, _ = working_set.compact(t, budget_chars=budget)
    assert working_set.compact(tight + _transcript(1)[1:], budget_chars=budget)[1]["compacted"]


# ---- steps ------------------------------------------------------------------

def _read_call(i):
    return ModelResponse(text=f"note {i}: looked at part {i}", tool_calls=[
        {"id": str(i), "name": "fs__list", "input": {"dir": "."}}])


def test_steps_are_unlimited_unless_a_limit_is_given(tmp_path):
    ctx = tmp_ctx(tmp_path)
    script = [_read_call(i) for i in range(55)] + [ModelResponse(text="all done")]
    out = AgentLoop(ctx, ScriptedGateway(script)).run("look around")
    assert out["text"] == "all done" and out["steps"] == 56
    assert out["step_limit"] is False


def test_a_step_limit_stops_the_run_and_says_so(tmp_path):
    ctx = tmp_ctx(tmp_path)
    gw = ScriptedGateway(default=_read_call(0))
    out = AgentLoop(ctx, gw, max_steps=3).run("look around")
    assert out["step_limit"] is True and out["steps"] == 3
    assert "reached the limit of 3 steps" in out["text"]
    assert "[agent] max_steps" in out["text"]


class _Recording(ScriptedGateway):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.tools_seen = []

    def complete(self, system, transcript, tools, audit_items=None):
        self.tools_seen.append(len(tools))
        return super().complete(system, transcript, tools, audit_items)


def test_at_the_step_limit_a_final_report_is_asked_for_without_tools(tmp_path):
    ctx = tmp_ctx(tmp_path)
    gw = _Recording([_read_call(0), _read_call(1),
                     ModelResponse(text="FINDINGS: a.sv:3 is dead logic")])
    out = AgentLoop(ctx, gw, max_steps=2, final_report=True).run("review")
    assert out["text"] == "FINDINGS: a.sv:3 is dead logic" and out["step_limit"]
    assert gw.tools_seen[-1] == 0 and all(n > 0 for n in gw.tools_seen[:-1])
    asked = [m for m in gw.transcripts if m.get("guard") == "final_report"]
    assert len(asked) == 1 and "all 2 of your steps" in asked[0]["content"]
    assert "reached the limit" not in out["text"]


def test_with_no_report_the_notes_made_along_the_way_come_back(tmp_path):
    ctx = tmp_ctx(tmp_path)
    gw = ScriptedGateway([_read_call(0), _read_call(1), ModelResponse(text="")])
    out = AgentLoop(ctx, gw, max_steps=2, final_report=True).run("review")
    assert out["text"].startswith("(no final report: stopped at its step limit.")
    assert "note 0: looked at part 0" in out["text"] and "note 1" in out["text"]
    # a genuine answer is left alone
    done = AgentLoop(tmp_ctx(tmp_path), ScriptedGateway([ModelResponse(text="fine")]),
                     max_steps=2, final_report=True).run("review")
    assert done["text"] == "fine" and not done["step_limit"]


def test_a_failed_model_call_still_returns_the_notes(tmp_path):
    ctx = tmp_ctx(tmp_path)

    class Dies(TimeoutGateway):
        def __init__(self):
            super().__init__([], "fake:slow")
            self.first = True

        def complete(self, *a, **k):
            if self.first:
                self.first = False
                return ModelResponse(text="the reset is asynchronous", tool_calls=[
                    {"id": "1", "name": "fs__read", "input": {"path": "rtl/a.sv"}}])
            return super().complete(*a, **k)

    out = AgentLoop(ctx, Dies(), final_report=True).run("review")
    assert out["error"] and out["timed_out"]
    assert "the reset is asynchronous" in out["notes"] and "rtl/a.sv" in out["notes"]


# ---- step limits in config --------------------------------------------------

def test_step_limits_come_from_config_and_default_to_none(tmp_path):
    ws = tmp_ctx(tmp_path).ws
    assert ws.agent_max_steps() is None
    assert ws.subagent_max_steps("reviewer") is None and not ws.config_warnings
    ws = tmp_ctx(tmp_path, config='[project]\nname="t"\n[agent]\nmax_steps = 60\n'
                                  '[agent.subagent_steps]\ndefault = 30\nreviewer = 12\n'
                                  'lint-fixer = "unlimited"\n').ws
    assert ws.agent_max_steps() == 60
    assert ws.subagent_max_steps("reviewer") == 12
    assert ws.subagent_max_steps("wave-analyst") == 30
    assert ws.subagent_max_steps("lint-fixer") is None
    assert not ws.config_warnings


def test_an_unreadable_step_limit_is_reported(tmp_path):
    ws = tmp_ctx(tmp_path, config='[project]\nname="t"\n[agent]\nmax_steps = 0\n'
                                  '[agent.subagent_steps]\nreviewer = "many"\n'
                                  'reviewr = 5\n').ws
    assert ws.agent_max_steps() is None and ws.subagent_max_steps("reviewer") is None
    text = "\n".join(ws.config_warnings)
    assert "[agent] max_steps = 0 is not a usable step limit" in text
    assert "[agent.subagent_steps] reviewer = 'many'" in text and "NOT limited" in text
    assert "[agent.subagent_steps] reviewr is not a subagent role" in text


def test_roles_carry_no_step_limit_of_their_own():
    from chipchamp.agent.roles import builtin_roles
    assert all(r.max_steps is None for r in builtin_roles().values())


# ---- subagents: nothing is lost ---------------------------------------------

def _sub(script, default=None):
    return ScriptedGateway(script, ref="fake:sub", default=default)


def test_a_subagent_report_and_transcript_are_saved(tmp_path):
    ctx = tmp_ctx(tmp_path)
    report = "## Findings\n" + "\n".join(f"- rtl/a.sv:{i} finding {i}" for i in range(400))
    assert len(report) > 9_000
    orch = Orchestrator(ctx, lambda role: _sub([_read_call(0), ModelResponse(text=report)]))
    res = orch.run([SubagentTask(role="reviewer", prompt="review a.sv", label="area lens")])[0]
    assert res.text == report and res.stopped == "" and res.error is None
    assert res.report.startswith(".chipchamp/subagents/") and res.report.endswith("01-area-lens.md")
    saved = (tmp_path / res.report).read_text()
    assert saved.endswith(report + "\n") and "- outcome: finished" in saved
    turns = json.loads((tmp_path / res.transcript).read_text())["messages"]
    assert turns[0]["content"] == "review a.sv" and turns[-1]["content"] == report
    # the parent can read the file with its own tools
    from chipchamp.tools import all_tools
    assert "finding 0" in all_tools()["fs.read"].handler(ctx, path=res.report)["content"]


def test_a_subagent_that_runs_out_of_steps_still_reports(tmp_path):
    ctx = tmp_ctx(tmp_path, config='[project]\nname="t"\n'
                                   '[agent.subagent_steps]\nreviewer = 2\n')
    gw = _sub([_read_call(0), _read_call(1), ModelResponse(text="WHAT I FOUND: x")])
    res = Orchestrator(ctx, lambda role: gw).run(
        [SubagentTask(role="reviewer", prompt="p", label="power")])[0]
    assert res.stopped == "step_limit" and res.text == "WHAT I FOUND: x"
    assert "stopped at its step limit" in (tmp_path / res.report).read_text()
    # and with no limit configured it simply keeps going
    free = Orchestrator(tmp_ctx(tmp_path / "b"), lambda role: _sub(
        [_read_call(i) for i in range(30)] + [ModelResponse(text="finished late")]))
    late = free.run([SubagentTask(role="reviewer", prompt="p", label="x")])[0]
    assert late.text == "finished late" and late.steps == 31 and late.stopped == ""


def test_a_subagent_whose_model_fails_keeps_its_notes(tmp_path):
    ctx = tmp_ctx(tmp_path)

    class Dies(TimeoutGateway):
        def __init__(self):
            super().__init__([], "fake:slow")
            self.n = 0

        def complete(self, *a, **k):
            self.n += 1
            if self.n == 1:
                return ModelResponse(text="the adder is duplicated", tool_calls=[
                    {"id": "1", "name": "fs__list", "input": {"dir": "."}}])
            return super().complete(*a, **k)

    res = Orchestrator(ctx, lambda role: Dies()).run(
        [SubagentTask(role="reviewer", prompt="p", label="timing")])[0]
    assert res.stopped == "error" and "timed out" in res.error
    assert "the adder is duplicated" in res.text
    assert "the adder is duplicated" in (tmp_path / res.report).read_text()


def test_the_parent_gets_whole_reports_or_a_pointer_never_a_silent_cut(tmp_path):
    ctx = tmp_ctx(tmp_path)
    mk = lambda label, text: NS(label=label, role="reviewer", steps=3, jobs=[], edited=[],
                                error=None, text=text, stopped="",
                                report=f".chipchamp/subagents/S-1/{label}.md")
    # 5,000 characters used to be cut at 4,000; two of them fit a result whole
    out = spawn_result(ctx, [mk("a", "x" * 5000), mk("b", "y" * 5000)], "")
    assert [len(s["findings"]) for s in out["subagents"]] == [5000, 5000]
    # four long ones do not: each gets an equal share and says where the rest is
    big = spawn_result(ctx, [mk(n, "z" * 20_000) for n in "abcd"],
                       str(tmp_path / ".chipchamp/subagents/S-1"))
    for s in big["subagents"]:
        assert "more chars: the full report is in .chipchamp/subagents/S-1/" in s["findings"]
        assert s["report"].endswith(f"{s['label']}.md")
    assert len(json.dumps(big)) <= ctx.limits.result_chars
    assert ".chipchamp/subagents/S-1/" in big["note"]
    # a larger window carries more of each report
    ctx.limits = limits.Limits(result_chars=40_000)
    wide = spawn_result(ctx, [mk(n, "z" * 20_000) for n in "abcd"], "")
    assert len(wide["subagents"][0]["findings"]) > 2 * len(big["subagents"][0]["findings"])


def test_the_final_report_falls_back_to_declared_tools_when_refused(tmp_path):
    """Some APIs reject a conversation holding tool calls when the request
    declares no tools. The report is then asked for with the catalog in place."""
    ctx = tmp_ctx(tmp_path)

    class Strict(_Recording):
        def complete(self, system, transcript, tools, audit_items=None):
            if not tools:
                self.tools_seen.append(0)
                raise ValueError("400: tool calls present but no tools defined")
            return super().complete(system, transcript, tools, audit_items)

    gw = Strict([_read_call(0), ModelResponse(text="REPORT: nothing wrong")])
    out = AgentLoop(ctx, gw, max_steps=1, final_report=True).run("review")
    assert out["text"] == "REPORT: nothing wrong"
    assert gw.tools_seen[1] == 0 and gw.tools_seen[2] > 0
