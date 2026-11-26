"""Chipchamp's vocabulary <-> ACP's. Pure functions, no I/O beyond reading a
file for a diff: what a tool call is called in the editor, which files it
points at, what its result looks like, and what a prompt or a saved
conversation becomes on the other side.
"""
from __future__ import annotations

import json
import os
from typing import Iterator, Optional
from urllib.parse import unquote, urlsplit

MAX_DIFF_BYTES = 512 * 1024      # a file bigger than this is shown as text, not a diff
MAX_RESULT_CHARS = 4000          # of a tool result, in the editor's tool card
MAX_RAW_BYTES = 64 * 1024        # of a result attached verbatim as rawOutput
MAX_CONTEXT_CHARS = 60_000       # of one file the editor attached to a prompt

# ---- tool calls -----------------------------------------------------------------

_KIND = {
    "fs.read": "read", "fs.list": "search", "fs.grep": "search",
    "fs.write": "edit", "fs.edit": "edit", "fs.delete": "delete",
    "checkpoint.restore": "edit", "research": "fetch",
    "report.done": "other", "evidence.bundle": "other", "mr.prepare": "other",
    "agent.spawn": "other", "tools.load": "other", "policy.check": "read",
}
_SEARCH_WORDS = ("search", "find", "grep", "match", "list")
_DESC_KEYS = ("path", "test", "tag", "top", "module", "spec", "branch", "job", "query")


def tool_kind(name: str, tool=None) -> str:
    """One of ACP's kinds; it picks the icon and how the editor asks for
    permission, nothing more."""
    if name in _KIND:
        return _KIND[name]
    group = getattr(tool, "group", "")
    leaf = name.rsplit(".", 1)[-1]
    if group == "plan" or name.startswith("note."):
        return "think"
    if group == "web":
        return "fetch"
    if any(w in leaf for w in _SEARCH_WORDS):
        return "search"
    if getattr(tool, "cost", "") in ("metered", "licensed") or leaf == "run":
        return "execute"
    perm = getattr(tool, "permission", "")
    if perm == "write":
        return "edit"
    if perm == "read":
        return "read"
    return "other"


def tool_title(name: str, args: Optional[dict], label: str = "") -> str:
    a = args if isinstance(args, dict) else {}
    desc = ""
    for key in _DESC_KEYS:
        if a.get(key) not in (None, ""):
            desc = str(a[key])
            break
    title = f"{name} {desc}".strip()
    if len(title) > 100:
        title = title[:99] + "…"
    return f"[{label}] {title}" if label else title


def abs_in_root(root: str, path) -> Optional[str]:
    """The absolute form of a workspace path, or None when it is not one.
    ACP wants absolute paths everywhere; the agent speaks relative ones."""
    if not isinstance(path, str) or not path.strip():
        return None
    root = os.path.realpath(root)
    ap = os.path.normpath(path if os.path.isabs(path) else os.path.join(root, path))
    if ap != root and not ap.startswith(root + os.sep):
        return None
    return ap


def locations(root: str, args: Optional[dict], result=None, limit: int = 8) -> list[dict]:
    """Files this call touches: the path it was given, then any file:line
    its result reports (lint and compile diagnostics), errors first."""
    out: list[dict] = []
    seen: set = set()

    def add(path, line=None):
        ap = abs_in_root(root, path)
        if ap is None or (ap, line) in seen or len(out) >= limit:
            return
        seen.add((ap, line))
        loc = {"path": ap}
        if isinstance(line, int) and line > 0:
            loc["line"] = line
        out.append(loc)

    a = args if isinstance(args, dict) else {}
    if a.get("path"):
        add(a["path"], a.get("start") if isinstance(a.get("start"), int) else None)
    if isinstance(result, dict):
        rows = [r for v in result.values() if isinstance(v, list)
                for r in v if isinstance(r, dict) and r.get("file")]
        rows.sort(key=lambda r: r.get("severity") != "error")
        for r in rows:
            add(r["file"], r.get("line"))
    return out


def result_status(result) -> str:
    if isinstance(result, dict) and (result.get("denied") or result.get("error")):
        return "failed"
    return "completed"


def result_text(result, limit: int = MAX_RESULT_CHARS) -> str:
    """What the editor shows under a finished tool call."""
    if not isinstance(result, dict):
        return str(result)[:limit]
    if result.get("denied"):
        return str(result.get("note") or "not approved")
    if result.get("error"):
        return str(result["error"])[:limit]
    head = result.get("summary") if isinstance(result.get("summary"), str) else ""
    body = json.dumps(result, indent=2, default=str, ensure_ascii=False)
    if len(body) > limit:
        body = body[:limit] + "\n… (truncated)"
    return (head + "\n\n" if head else "") + "```json\n" + body + "\n```"


def raw_output(result):
    """The result itself, when it is small enough to be worth shipping."""
    try:
        if len(json.dumps(result, default=str)) <= MAX_RAW_BYTES:
            return result
    except (TypeError, ValueError):
        pass
    return None


def text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def text_content(text: str) -> dict:
    return {"type": "content", "content": text_block(text)}


def read_small(path: Optional[str]) -> Optional[str]:
    """A file's text for a diff; None when absent, binary or too big."""
    if not path:
        return None
    try:
        if os.path.getsize(path) > MAX_DIFF_BYTES:
            return None
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return None


def diff_content(path: str, old: Optional[str], new: str) -> dict:
    out = {"type": "diff", "path": path, "newText": new}
    if old is not None:
        out["oldText"] = old
    return out


def proposed_diff(name: str, args: Optional[dict], path: Optional[str],
                  old: Optional[str]) -> Optional[dict]:
    """The change a write WOULD make, for the approval prompt — the human
    decides on the diff, not on the tool name."""
    a = args if isinstance(args, dict) else {}
    if not path:
        return None
    if name == "fs.write" and isinstance(a.get("content"), str):
        return diff_content(path, old, a["content"])
    if (name == "fs.edit" and old is not None and isinstance(a.get("old"), str)
            and isinstance(a.get("new"), str) and a["old"] and a["old"] in old):
        return diff_content(path, old, old.replace(a["old"], a["new"], 1))
    return None


# ---- plan -----------------------------------------------------------------------

_PLAN_STATUS = {"pending": "pending", "in_progress": "in_progress",
                "done": "completed", "skipped": "completed"}


def plan_entries(plan) -> list[dict]:
    return [{"content": str(s.get("step", "")), "priority": "medium",
             "status": _PLAN_STATUS.get(s.get("status"), "pending")}
            for s in (plan or []) if isinstance(s, dict) and s.get("step")]


# ---- prompts --------------------------------------------------------------------

def _uri_to_ref(uri: str, root: str) -> str:
    """`file:///abs/ws/rtl/a.sv#L10` -> `rtl/a.sv (L10)`: the name the agent's
    own tools accept. Anything outside the workspace keeps its full form."""
    if not isinstance(uri, str) or not uri:
        return ""
    parts = urlsplit(uri)
    if parts.scheme not in ("file", ""):
        return uri
    path = unquote(parts.path) or uri
    rroot = os.path.realpath(root)
    ap = os.path.realpath(path) if os.path.isabs(path) else path
    if os.path.isabs(ap) and (ap == rroot or ap.startswith(rroot + os.sep)):
        ap = os.path.relpath(ap, rroot)
    return ap + (f" ({unquote(parts.fragment)})" if parts.fragment else "")


def prompt_text(blocks, root: str) -> str:
    """ACP content blocks -> the single string the agent loop takes.

    Text and file mentions stay inline, in order (an editor splits "look at
    @fifo.sv please" into three blocks). Files the editor attached WITH
    their content are named inline and quoted in full after the message."""
    inline: list[str] = []
    attached: list[str] = []
    for b in blocks if isinstance(blocks, list) else []:
        if not isinstance(b, dict):
            continue
        kind = b.get("type")
        if kind == "text":
            inline.append(str(b.get("text", "")))
        elif kind == "resource_link":
            inline.append(f"`{_uri_to_ref(b.get('uri', ''), root) or b.get('name', '')}`")
        elif kind == "resource":
            res = b.get("resource") if isinstance(b.get("resource"), dict) else {}
            ref = _uri_to_ref(res.get("uri", ""), root) or "attachment"
            inline.append(f"`{ref}`")
            if isinstance(res.get("text"), str):
                body = res["text"]
                if len(body) > MAX_CONTEXT_CHARS:
                    body = body[:MAX_CONTEXT_CHARS] + "\n… (truncated)"
                attached.append(f"[Attached by the editor: {ref}]\n```\n{body}\n```")
            else:
                attached.append(f"[Attached by the editor: {ref} — binary, not shown]")
        elif kind in ("image", "audio"):
            inline.append(f"[{kind} attachment not shown: this agent reads text only]")
    text = "".join(inline).strip()
    return "\n\n".join([text] + attached) if attached else text


# ---- replaying a saved conversation ---------------------------------------------

def _update(session_update: str, /, **fields) -> dict:
    return {"sessionUpdate": session_update, **fields}


def message_chunk(kind: str, text: str) -> dict:
    return _update(kind, content=text_block(text))


def replay(messages: list, tools: dict, root: str) -> Iterator[dict]:
    """A stored transcript as the `session/update`s that would have produced
    it. The loop's own synthetic turns (guards, nudges) are not the user's
    words and are left out."""
    msgs = [m for m in messages if isinstance(m, dict)]
    marked = any("input" in m for m in msgs)
    outputs: dict = {}
    for m in msgs:
        if m.get("role") == "tool" and isinstance(m.get("content"), list):
            for r in m["content"]:
                if isinstance(r, dict):
                    outputs[r.get("id")] = r.get("output", "")
    n = 0
    for m in msgs:
        role, content = m.get("role"), m.get("content")
        if role == "user":
            if not isinstance(content, str) or not content.strip():
                continue
            if m.get("guard") or (marked and not m.get("input")):
                continue
            yield message_chunk("user_message_chunk", content)
        elif role == "assistant":
            if isinstance(content, str) and content.strip():
                yield message_chunk("agent_message_chunk", content)
            for call in m.get("tool_calls") or []:
                n += 1
                name = str(call.get("name", "")).replace("__", ".")
                args = call.get("input") if isinstance(call.get("input"), dict) else {}
                out = outputs.get(call.get("id"), "")
                try:
                    parsed = json.loads(out) if isinstance(out, str) else out
                except ValueError:
                    parsed = None
                text = out if isinstance(out, str) else json.dumps(out, default=str)
                if len(text) > MAX_RESULT_CHARS:
                    text = text[:MAX_RESULT_CHARS] + "\n… (truncated)"
                yield _update(
                    "tool_call", toolCallId=f"replay_{n}",
                    title=tool_title(name, args), kind=tool_kind(name, tools.get(name)),
                    status=result_status(parsed), rawInput=args,
                    locations=locations(root, args),
                    content=[text_content(text)] if text else [])
