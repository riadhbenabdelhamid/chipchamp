"""JSON-RPC 2.0 over a byte stream, one message per line, both directions.

ACP is symmetric: the editor sends requests to the agent, and the agent sends
requests back (asking for a permission). So this is a peer, not a server:

  * one thread READS — it routes responses to whoever is waiting on them and
    hands everything else to `on_message`;
  * one thread WRITES — the only code that touches the output stream. A turn
    can be interrupted at any instant (that is how cancel works); if the
    interrupted thread were the one writing, half a line would reach the
    editor and the stream would be garbage from then on. Callers only put a
    message on a queue, which cannot be torn.
"""
from __future__ import annotations

import json
import queue
import threading
from typing import Callable, Optional

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND = -32700, -32600, -32601
INVALID_PARAMS, INTERNAL_ERROR, NOT_FOUND = -32602, -32603, -32002


class RpcError(Exception):
    """An error to send back (raised by a handler) or one the peer sent us."""

    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


class RequestAborted(Exception):
    """Our own outgoing request will never be answered: the turn it belonged
    to was cancelled, or the connection closed."""


class _Slot:
    __slots__ = ("event", "tag", "result", "error", "aborted")

    def __init__(self, tag: str):
        self.event = threading.Event()
        self.tag = tag
        self.result = None
        self.error: Optional[dict] = None
        self.aborted = False


class Peer:
    def __init__(self, rfile, wfile, log: Optional[Callable[[str], None]] = None):
        self._r, self._w = rfile, wfile
        self._log = log or (lambda _m: None)
        self._out: queue.Queue = queue.Queue()
        self._pending: dict[int, _Slot] = {}
        self._lock = threading.Lock()
        self._next_id = 0
        self.closed = threading.Event()
        self._threads: list[threading.Thread] = []

    # ---- lifecycle -------------------------------------------------------------

    def start(self, on_message: Callable[[Optional[dict]], None]) -> None:
        """`on_message(msg)` runs on the reader thread for every incoming
        request or notification; `on_message(None)` once, at end of input."""
        for target, args in ((self._write_loop, ()), (self._read_loop, (on_message,))):
            t = threading.Thread(target=target, args=args, daemon=True,
                                 name=f"acp-{target.__name__.strip('_')}")
            t.start()
            self._threads.append(t)

    def close(self, timeout: float = 5.0) -> None:
        """Flush what is queued, then stop writing."""
        self._out.put(None)
        if self._threads:
            self._threads[0].join(timeout)

    # ---- sending ---------------------------------------------------------------

    def send(self, msg: dict) -> None:
        self._out.put(msg)

    def notify(self, method: str, params: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def respond(self, msg_id, result) -> None:
        self.send({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def fail(self, msg_id, code: int, message: str, data=None) -> None:
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self.send({"jsonrpc": "2.0", "id": msg_id, "error": err})

    def request(self, method: str, params: dict, tag: str = "") -> dict:
        """Send a request and block until the peer answers. `tag` groups
        requests so `abort(tag)` can release every waiter of one session."""
        if self.closed.is_set():
            raise RequestAborted(method)
        slot = _Slot(tag)
        with self._lock:
            self._next_id += 1
            msg_id = self._next_id
            self._pending[msg_id] = slot
        self.send({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
        try:
            slot.event.wait()
        finally:
            with self._lock:
                self._pending.pop(msg_id, None)
        if slot.aborted:
            raise RequestAborted(method)
        if slot.error is not None:
            raise RpcError(int(slot.error.get("code", INTERNAL_ERROR)),
                           str(slot.error.get("message", "")), slot.error.get("data"))
        return slot.result if isinstance(slot.result, dict) else {}

    def abort(self, tag: Optional[str] = None) -> None:
        """Release waiters (all of them when `tag` is None)."""
        with self._lock:
            slots = [s for s in self._pending.values() if tag is None or s.tag == tag]
        for s in slots:
            s.aborted = True
            s.event.set()

    # ---- threads ---------------------------------------------------------------

    def _write_loop(self) -> None:
        while True:
            msg = self._out.get()
            if msg is None:
                return
            try:
                # json escapes every newline inside a string, so one message
                # is always exactly one line
                line = json.dumps(msg, ensure_ascii=False, separators=(",", ":"),
                                  default=str) + "\n"
                self._w.write(line.encode("utf-8"))
                self._w.flush()
            except (OSError, ValueError):       # the editor went away
                self.closed.set()
                self.abort()
                return

    def _read_loop(self, on_message) -> None:
        try:
            for raw in self._r:
                line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) \
                    else str(raw).strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.fail(None, PARSE_ERROR, "parse error: not a JSON message")
                    continue
                if not isinstance(msg, dict):
                    self.fail(None, INVALID_REQUEST, "a message must be a JSON object")
                    continue
                if "method" not in msg and "id" in msg:
                    self._resolve(msg)
                    continue
                try:
                    on_message(msg)
                except Exception as e:           # never let one message end the reader
                    self._log(f"acp: dropped {msg.get('method')}: {type(e).__name__}: {e}")
        except (OSError, ValueError):
            pass
        finally:
            self.closed.set()
            self.abort()
            on_message(None)

    def _resolve(self, msg: dict) -> None:
        with self._lock:
            slot = self._pending.get(msg.get("id"))
        if slot is None:
            return
        if isinstance(msg.get("error"), dict):
            slot.error = msg["error"]
        else:
            slot.result = msg.get("result")
        slot.event.set()
