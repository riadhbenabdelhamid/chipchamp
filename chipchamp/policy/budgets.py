"""Per-task budgets (SPEC §12.4, FR-BUDG-01).

Nothing is capped unless the project asks for it: every ceiling defaults to
"no limit", and a number under ``[budgets.default]`` turns that one on. A
built-in ceiling was wrong for somebody whatever it was set to — three heavy
jobs is one long physical-design loop too many and half a binary search — so
the choice belongs to whoever knows what a job costs on their machine.

Exceeding a ceiling that IS set *pauses* the task and asks the human — it never
silently degrades a gate. The ledger counts usage either way, and is surfaced
in the evidence bundle (cost accounting).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import threading
from typing import Optional


class BudgetExceeded(Exception):
    """A budget ceiling was reached and the human did not authorize the overrun.

    Raised at the submission boundary (ToolContext.submit) rather than returned,
    so no caller can proceed by ignoring a return value — the point of a ceiling
    is that it cannot be walked past inattentively."""


# Ledger kind -> the key the user must edit under [budgets.default]. The
# approver used to say "raise v3_submissions in config.toml" — a key that
# does not exist (it is v3_submissions_per_task), with no section named:
# the same bug class as the old [budget]/[budgets.default] mismatch.
CONFIG_KEYS = {
    "v3_submissions": "v3_submissions_per_task",
    "license_hours": "license_hours",
    "cpu_hours": "cpu_hours",
    "model_tokens": "model_tokens",
}


def config_hint(kind: str) -> str:
    """'[budgets.default] <key>' for a ledger kind — what to edit, where."""
    return f"[budgets.default] {CONFIG_KEYS.get(kind, kind)}"


# What a config file may write to say "no limit" out loud. Leaving the key out
# means the same; the words exist so a machine-local overlay can lift a ceiling
# the project config set (an overlay can replace a key, never remove one).
UNLIMITED_WORDS = ("unlimited", "none", "off")


def parse_limit(value, kind=int):
    """One ``[budgets.default]`` value -> (limit, problem).

    ``None`` as the limit means no ceiling. ``0`` is a real ceiling — nothing
    of that kind may run — not a spelling of unlimited. `problem` is a short
    description of a value that could not be read ("" when it could); the
    limit is then None, and the caller is expected to say so."""
    if value is None:
        return None, ""
    if isinstance(value, str):
        if value.strip().lower() in UNLIMITED_WORDS:
            return None, ""
        return None, f"{value!r} is not a number or \"unlimited\""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{value!r} is not a number or \"unlimited\""
    if value < 0 or value != value or value == math.inf:
        return None, f"{value!r} is not a usable limit"
    if kind is int and value != int(value):
        return None, f"{value!r} must be a whole number"
    return kind(value), ""


def _used_of(used, limit) -> str:
    return f"{used} (no limit)" if limit is None else f"{used}/{limit}"


@dataclass
class Budget:
    """Ceilings for one session. ``None`` is no limit, and the default."""
    v3_submissions: Optional[int] = None
    license_hours: Optional[float] = None
    cpu_hours: Optional[float] = None
    model_tokens: Optional[int] = None


@dataclass
class BudgetLedger:
    budget: Budget = field(default_factory=Budget)
    v3_used: int = 0
    license_seconds: float = 0.0
    cpu_seconds: float = 0.0
    tokens_used: int = 0

    def __post_init__(self):
        self._lock = threading.RLock()
        self._charged_jobs: set[str] = set()

    def reserve_v3(self) -> tuple[bool, str]:
        with self._lock:
            ok, why = self.can_submit_v3()
            if ok:
                self.v3_used += 1
            return ok, why

    def refund_v3(self) -> None:
        with self._lock:
            self.v3_used = max(0, self.v3_used - 1)

    def can_submit_v3(self) -> tuple[bool, str]:
        cap = self.budget.v3_submissions
        if cap is not None and self.v3_used >= cap:
            return False, (f"V3 submission budget exhausted "
                           f"({self.v3_used}/{cap}) — pausing for human")
        return True, ""

    def v3_remaining(self) -> Optional[int]:
        """Heavy jobs still allowed, or None when there is no ceiling."""
        cap = self.budget.v3_submissions
        return None if cap is None else max(0, cap - self.v3_used)

    def can_spend_license(self, seconds: float) -> tuple[bool, str]:
        cap = self.budget.license_hours
        if cap is not None and (self.license_seconds + seconds) / 3600.0 > cap:
            return False, "license-hour budget would be exceeded — pausing for human"
        return True, ""

    def license_seconds_left(self) -> float:
        """Licensed run time still allowed; infinite when there is no ceiling."""
        cap = self.budget.license_hours
        return math.inf if cap is None else max(0.0, cap * 3600 - self.license_seconds)

    def cpu_seconds_left(self) -> float:
        """Run time still allowed; infinite when there is no ceiling."""
        cap = self.budget.cpu_hours
        return math.inf if cap is None else max(0.0, cap * 3600 - self.cpu_seconds)

    def can_spend_tokens(self, n: int = 0) -> tuple[bool, str]:
        """Checked before each model call. The model is told its budget in the
        system prompt, but telling a model its ceiling is not a ceiling — this
        is the part that actually holds."""
        cap = self.budget.model_tokens
        if cap is not None and self.tokens_used + max(0, n) > cap:
            return False, (f"model-token budget exhausted "
                           f"({self.tokens_used}/{cap}) — pausing for human")
        return True, ""

    def record_job(self, rec) -> None:
        with self._lock:
            if rec.id in self._charged_jobs or getattr(rec, "cached", False):
                return
            self._charged_jobs.add(rec.id)
            self.cpu_seconds += rec.cpu_seconds
            self.license_seconds += rec.license_seconds

    def record_v3(self) -> None:
        with self._lock:
            self.v3_used += 1

    def record_tokens(self, n: int) -> None:
        with self._lock:
            self.tokens_used += n

    def snapshot(self) -> dict:
        b = self.budget
        return {
            "v3_submissions": _used_of(self.v3_used, b.v3_submissions),
            "license_hours": _used_of(f"{self.license_seconds/3600:.2f}", b.license_hours),
            "cpu_hours": _used_of(f"{self.cpu_seconds/3600:.3f}", b.cpu_hours),
            "model_tokens": _used_of(self.tokens_used, b.model_tokens),
        }
