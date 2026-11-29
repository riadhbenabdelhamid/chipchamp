"""Sizes that follow the model's real context window.

Three numbers decide how much of a session the model can see at once: how long
the transcript may grow before old tool results are evicted, how large one tool
result may be, and how much of a file one read returns. They were three
constants — 60,000, 12,000 and 8,000 characters — sized for a 32k-token model
and applied to every model alike.

That was wrong in both directions. A server giving each request 65,536 tokens
was treated as if it had a quarter of that: the transcript hit its ceiling
after a handful of file reads, and every step from then on evicted something
and made the server read the whole prompt again. A model with a genuinely
small window got results sized for a larger one.

Unlike a budget, these cannot simply be switched off: the window is a physical
limit, and a prompt that overruns it is refused or silently cut by the server.
So they stay finite, but they are derived — from the window the config states,
or else the one the server reports — and each can still be set by hand.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

# ~3.6 characters per token, and 55% of the window for the transcript: the
# rest is the system prompt, the tool schemas and room for the answer.
CHARS_PER_TOKEN = 3.6
TRANSCRIPT_SHARE = 0.55
# With no signal at all: comfortable for a 32k model, since guessing large on
# a small local model is the failure these limits exist to prevent.
DEFAULT_TRANSCRIPT = 60_000
MIN_TRANSCRIPT = 8_000
# One tool result may take a fifth of the transcript, one file read two
# fifteenths. On the default transcript those are the old 12,000 and 8,000.
RESULT_SHARE = 0.20
READ_SHARE = 2 / 15
RESULT_BOUNDS = (4_000, 60_000)
READ_BOUNDS = (3_000, 40_000)
# After an eviction the transcript is brought down to this share of its
# budget, not just under it — see working_set.compact.
EVICT_TO = 0.6


@dataclass(frozen=True)
class Limits:
    """What one session may put in front of its model. Characters, except the
    window, which is in tokens because that is how servers state it."""
    window_tokens: int = 0            # 0: nobody told us
    window_source: str = ""           # "config" | "server" | ""
    slots: int = 0                    # requests the server runs at once; 0 unknown
    transcript_chars: int = DEFAULT_TRANSCRIPT   # 0: never evict
    result_chars: int = 12_000
    read_chars: int = 8_000

    @property
    def evict_to_chars(self) -> int:
        return int(self.transcript_chars * EVICT_TO)

    def describe(self) -> str:
        if self.window_tokens:
            where = (f"{self.window_tokens:,}-token window "
                     f"({'reported by the server' if self.window_source == 'server' else 'from config'})")
        else:
            where = "window unknown, using defaults"
        tr = (f"{self.transcript_chars:,}" if self.transcript_chars
              else "unbounded")
        return (f"{where}: transcript {tr} chars, one result "
                f"{self.result_chars:,}, one read {self.read_chars:,}")


def _clamp(value: float, bounds: tuple[int, int]) -> int:
    return int(max(bounds[0], min(bounds[1], value)))


def _positive_int(value) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 and not isinstance(value, bool) else 0


# ---- what the server says ---------------------------------------------------

_PROBE_TTL = 60.0
_probed: dict[tuple, tuple[float, int, int]] = {}
_probe_lock = threading.Lock()


def _get_json(url: str, headers: dict, timeout: float):
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def server_window(gateway, timeout: float = 2.0) -> tuple[int, int]:
    """(tokens one request may use, requests served at once), as the model's
    own server reports them — (0, 0) for anything it does not say.

    Only local servers are asked: they are where the window is a launch
    setting that differs from machine to machine. llama.cpp states both
    numbers on ``/props``; LM Studio states the loaded context per model.
    Never raises, and the answer is cached briefly — a session asks once at
    the start and once per fan-out.
    """
    prov = getattr(gateway, "provider", None)
    cfg = getattr(prov, "config", None)
    base = str(getattr(cfg, "base_url", "") or "").rstrip("/")
    if not base or not getattr(cfg, "local", False):
        return 0, 0
    model = str(getattr(gateway, "model", "") or "")
    key = (base, model)
    now = time.monotonic()
    with _probe_lock:
        hit = _probed.get(key)
        if hit and now - hit[0] < _PROBE_TTL:
            return hit[1], hit[2]
    root = base[:-3].rstrip("/") if base.endswith("/v1") else base
    name = str(getattr(cfg, "name", "") or "").lower()
    try:
        headers = dict(prov._headers())
    except Exception:
        headers = {}
    window = slots = 0
    try:
        if name in ("lmstudio", "lm-studio", "lm_studio") or ":1234" in base:
            data = _get_json(f"{root}/api/v0/models/{urllib.parse.quote(model)}",
                             headers, timeout)
            window = _positive_int(data.get("loaded_context_length"))
        elif name != "ollama" and ":11434" not in base:
            # llama.cpp. n_ctx here is PER SLOT: the server divides --ctx-size
            # by --parallel, and that quotient is what one request gets.
            data = _get_json(f"{root}/props", headers, timeout)
            window = _positive_int(
                (data.get("default_generation_settings") or {}).get("n_ctx"))
            slots = _positive_int(data.get("total_slots"))
    except Exception:
        window = slots = 0          # down, keyed, or not that kind of server
    with _probe_lock:
        _probed[key] = (now, window, slots)
    return window, slots


def forget_probes() -> None:
    """Drop cached server answers (tests; a server restarted mid-session)."""
    with _probe_lock:
        _probed.clear()


# ---- the limits themselves --------------------------------------------------

def limits_for(gateway, config: Optional[dict] = None, *,
               probe: bool = True) -> Limits:
    """The limits for a session on `gateway`.

    The window comes from ``num_ctx`` in the model options when the config
    states one (it is what will be sent, so it is the truth), otherwise from
    the server. ``[model] context_chars`` still sets the transcript budget
    outright — ``0`` means never evict — and ``result_chars`` / ``read_chars``
    do the same for the other two.
    """
    cfg = ((config or {}).get("model") or {}) if isinstance(config, dict) else {}
    window, source, slots = 0, "", 0
    for src in (getattr(gateway, "options", None) or {}, cfg.get("options") or {}):
        try:
            window = max(window, _positive_int(src.get("num_ctx")))
        except AttributeError:
            continue
    if window:
        source = "config"
    if probe and gateway is not None:
        seen, slots = server_window(gateway)
        if not window and seen:
            window, source = seen, "server"
    derived = (max(MIN_TRANSCRIPT, int(window * CHARS_PER_TOKEN * TRANSCRIPT_SHARE))
               if window else DEFAULT_TRANSCRIPT)

    transcript = derived
    explicit = cfg.get("context_chars")
    if explicit is not None and not isinstance(explicit, bool):
        try:
            # 0 is a real answer, not a missing one: "never evict — I would
            # rather hit a hard wall than lose a body"
            transcript = 0 if int(explicit) == 0 else max(MIN_TRANSCRIPT, int(explicit))
        except (TypeError, ValueError):
            pass
    basis = transcript or derived
    result = _positive_int(cfg.get("result_chars")) or _clamp(basis * RESULT_SHARE,
                                                             RESULT_BOUNDS)
    read = _positive_int(cfg.get("read_chars")) or _clamp(basis * READ_SHARE,
                                                         READ_BOUNDS)
    # a read is delivered inside a result, with its path and line numbers
    read = min(read, max(1_000, result - 600))
    return Limits(window_tokens=window, window_source=source, slots=slots,
                  transcript_chars=transcript, result_chars=result,
                  read_chars=read)
