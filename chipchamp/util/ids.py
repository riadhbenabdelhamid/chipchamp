"""Identifier generation.

Job ids are sequential (``J-0001``) so a session's job history is stable and
readable (SPEC Appendix B uses ``J-8842``-style ids). Session ids embed a
timestamp for sorting. ``deterministic_id`` derives a stable id from content,
used where reproducibility matters more than uniqueness.
"""
from __future__ import annotations

import os
import threading
import time

from .hashing import sha256_text


def new_job_id(seq: int) -> str:
    return f"J-{seq:04d}"


_session_seq = {"base": "", "n": 0}
_session_lock = threading.Lock()


def new_session_id() -> str:
    # Monotonic-ish, human-sortable; not security-sensitive. One process can
    # open several sessions (an editor does, over ACP): two opened within the
    # same second used to get the SAME id, and so the same file on disk.
    base = f"S-{int(time.time())}-{os.getpid() % 10000:04d}"
    with _session_lock:
        if base == _session_seq["base"]:
            _session_seq["n"] += 1
            return f"{base}-{_session_seq['n']}"
        _session_seq.update(base=base, n=1)
        return base


def deterministic_id(prefix: str, *parts: str, n: int = 10) -> str:
    return f"{prefix}-{sha256_text('|'.join(parts))[:n]}"
