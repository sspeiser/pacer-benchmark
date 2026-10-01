"""
Harness interface: what any coding agent backend must provide for runner.py
to drive an experiment run and log comparable metrics.

The interface exists so that several harnesses can be run side by side
without changing runner.py. The harness identity is part of the run's branch
name (METHODOLOGY.md §4) and of every row, and rows are never pooled across
harnesses.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Protocol, TypedDict

from ._util import DEFAULT_TIMEOUT_S


class RunStats(TypedDict, total=False):
    # Core agent-loop shape
    turns: int
    resume_attempts: int
    tool_calls: int
    duration_s: float

    # Token / cost accounting. Any field a given harness can't report should be
    # left absent (not zero) so downstream analysis can distinguish "really
    # zero" from "this harness doesn't tell us."
    prompt_tokens: int
    completion_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    total_tokens: int
    # Reasoning ("thinking") tokens, a SUBSET of completion_tokens — do not add it in.
    # This is how a run says what its thinking setting actually amounted to, which is the
    # only honest answer when the setting itself is the model's own default and nobody can
    # state a number for it. Measured on the terra pilot: a third of all output tokens,
    # billed at the output rate. ABSENT where the harness cannot report it — claude-code
    # gets no separate figure from the Anthropic API, where thinking is folded into
    # output_tokens, and an absent field is unknown while a zero would be a claim
    # (invariant 10). See findings/2026-08-05-what-thinking-was-actually-on.md.
    reasoning_tokens: int
    # How many assistant messages were cut off at the provider's output ceiling. Absent
    # means none. If the LAST one was, the run did not finish and `termination_reason` is
    # `truncated` — pi's loop ends on a message with no tool call, and a truncated message
    # has none, so a cut-off run is otherwise indistinguishable from a completed one.
    truncated_messages: int
    # True when the token figures are a PARTIAL fallback, not the harness's
    # authoritative accounting: the run ended without a final usage/cost event
    # (the claude-code backgrounded-verify abnormal end), so only per-turn
    # output_tokens could be recovered — input/cache/cost are absent, and must not
    # be read as "really zero". Absent on a clean run.
    tokens_partial: bool
    cost_usd: float
    cost_by_model: dict[str, float]  # for harnesses that route to sub-models/subagents

    # Identity / provenance
    model_resolved: str | None       # model string as actually reported back, if it differs from requested
    session_id: str | None
    raw_log_path: str | None         # path to the full raw transcript, for later re-parsing without a re-run

    # Outcome
    completed: bool
    # How the run ended. Two groups:
    #
    # RESULTS (recorded in results.jsonl — the e2e score stands, whatever it is):
    #   "success"     — the agent finished on its own
    #   "max_turns"   — hit the turn backstop (see specs.yaml; a run budget, not a bug)
    #   "timeout"     — hit the wall-clock budget
    #   "no_progress" — the acceptance suite returned the identical failing set
    #                   repeatedly; the model reached a fixed point below full pass
    #   "error" | "unknown"
    #
    # NOT RESULTS (routed to invalid_runs.jsonl — infrastructure, not the model):
    #   "no_output"        — the provider never answered
    #   "oom_killed"       — the kernel OOM killer fired during the run
    #   "killed_externally"— SIGKILLed by something that was neither us nor the OOM
    #                        killer; cause unknown
    #   "harness_refused"  — the CLI ended in error before the model ever answered
    #   "provider_error"   — the last session ended on an API error the harness gave
    #                        up on (retries exhausted): server or provider stopped
    #                        answering mid-run
    termination_reason: str
    error_message: str | None
    retries: int                     # count of harness-level retried API calls, if the harness reports them
    exit_code: int | None


class Harness(Protocol):
    """
    One method: hand the agent a prompt in a working directory, let it work
    (full-autonomy / "YOLO" mode — the worktree is already isolated), and
    report back what happened.

    `max_turns` is a soft cap communicated to the harness where supported;
    harnesses that don't support an explicit cap should still respect it as
    best they can (e.g. a wrapper-level watchdog) and note the gap in a
    comment rather than silently ignoring it.
    """

    def run(
        self,
        impl_dir: Path,
        model: str,
        prompt: str,
        dry_run: bool,
        max_turns: int,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        stall_event: "threading.Event | None" = None,
        blocked_seconds: "Callable[[], float] | None" = None,
    ) -> RunStats:
        ...
