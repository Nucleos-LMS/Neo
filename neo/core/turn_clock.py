"""Per-turn phase clock — where ONE turn's time went (goal 3).

``turn_timings`` recorded send → delivered and nothing about WHICH harness ran
the turn, so "Neo's loop is slower than Claude Code" could not be checked
against a number. A :class:`TurnClock` rides a turn from the moment it is
accepted and is stamped by whichever engine runs it:

  accepted → context built → first model token → first tool → first visible
  → delivered

plus three totals: time spent waiting on the model, time spent running tools,
and how many model round-trips the turn took. ``row()`` is the exact kwargs
``Store.log_turn_timing`` takes for the phase columns.

Engines (the ``engine`` column):

  * ``neo``          — Neo's own loop (``neo.core.agent_loop``)
  * ``claude_code``  — the Claude Agent SDK / CLI harness
  * ``fast_lane``    — the one-call fast answer (``neo.web.fast_lane``)

Every method is cheap and never raises: telemetry must not cost a turn.
Times are monotonic, so a wall-clock step cannot fake a phase.
"""
from __future__ import annotations

import time
from typing import Any, Optional

ENGINE_NEO = "neo"
ENGINE_CLAUDE_CODE = "claude_code"
ENGINE_FAST_LANE = "fast_lane"
ENGINES = (ENGINE_NEO, ENGINE_CLAUDE_CODE, ENGINE_FAST_LANE)

# Phase marks a clock may carry, in turn order. ``row()`` turns each into
# ``<name>_ms`` (milliseconds since accepted).
PHASES = ("context_built", "first_token", "first_tool", "first_visible")


class TurnClock:
    """One turn's phase stamps. ``t0`` is when the turn was ACCEPTED, as a
    monotonic reading; pass ``accepted_wall`` (``time.time()``) instead when
    the turn was accepted in another process (the legacy worker is spawned
    after the session daemon accepted the message — that spawn is part of the
    turn's cost and must show)."""

    def __init__(self, *, accepted_wall: Optional[float] = None,
                 engine: Optional[str] = None,
                 model: Optional[str] = None) -> None:
        now_m, now_w = time.monotonic(), time.time()
        if accepted_wall is not None and 0 <= now_w - accepted_wall < 86400:
            self.t0 = now_m - (now_w - float(accepted_wall))
        else:
            self.t0 = now_m
        self.accepted_wall = now_w - (now_m - self.t0)
        self.engine = engine
        self.model = model
        self.marks: dict[str, int] = {}
        self.model_ms = 0
        self.tool_ms = 0
        self.round_trips = 0
        self.input_tokens: Optional[int] = None
        self.cache_read_tokens: Optional[int] = None

    # -- stamps ------------------------------------------------------------
    def elapsed_ms(self) -> int:
        return max(0, int((time.monotonic() - self.t0) * 1000))

    def mark(self, phase: str) -> None:
        """Stamp ``phase`` the FIRST time only (later calls are no-ops)."""
        if phase not in self.marks:
            self.marks[phase] = self.elapsed_ms()

    def add_model(self, ms: float, *, round_trips: int = 1) -> None:
        self.model_ms += max(0, int(ms))
        self.round_trips += max(0, int(round_trips))

    def add_tool(self, ms: float) -> None:
        self.tool_ms += max(0, int(ms))

    def add_usage(self, usage: Any) -> None:
        """Fold a provider usage block (OpenAI ``prompt_tokens`` /
        ``prompt_tokens_details.cached_tokens`` or Anthropic ``input_tokens``
        / ``cache_read_input_tokens`` / ``cache_creation_input_tokens``)."""
        if not isinstance(usage, dict):
            return
        try:
            if "input_tokens" in usage:
                inp = int(usage.get("input_tokens") or 0)
                cr = int(usage.get("cache_read_input_tokens") or 0)
                cw = int(usage.get("cache_creation_input_tokens") or 0)
                total = inp + cr + cw
            elif "prompt_tokens" in usage:
                total = int(usage.get("prompt_tokens") or 0)
                cr = int(((usage.get("prompt_tokens_details") or {})
                          .get("cached_tokens")) or 0)
            else:
                return
        except (TypeError, ValueError):
            return
        self.input_tokens = (self.input_tokens or 0) + total
        self.cache_read_tokens = (self.cache_read_tokens or 0) + cr

    # -- output ------------------------------------------------------------
    def row(self) -> dict:
        """The phase kwargs for ``Store.log_turn_timing``."""
        out: dict = {
            "engine": self.engine,
            "model": self.model,
            "model_ms": self.model_ms if self.round_trips else None,
            "tool_ms": self.tool_ms if (self.tool_ms or "first_tool" in self.marks) else None,
            "round_trips": self.round_trips or None,
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
        }
        for p in PHASES:
            if p == "first_visible":
                continue  # its own long-standing column/kwarg
            out[f"{p}_ms"] = self.marks.get(p)
        return out

    def first_visible_ms(self) -> Optional[int]:
        return self.marks.get("first_visible")

    def as_dict(self) -> dict:
        """Everything, for a harness or a log line."""
        d = self.row()
        d["first_visible_ms"] = self.first_visible_ms()
        d["total_ms"] = self.elapsed_ms()
        return d
